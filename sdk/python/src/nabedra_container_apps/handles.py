"""Handles and collections. Plan: SDK reference. Every method here is a remote call.

Paths follow the admin API of the Contracts section: ``CRUD /v1/{kind}``,
``CRUD /v1/apps/{app}/{pods,jobs,crons,routes,volumes}``, actions as ``POST {path}:{verb}``.
"""

from __future__ import annotations

from copy import copy
import json
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Generic, Iterator, List, Optional, Type, TypeVar, Union, cast, overload

from .credentials import Secret
from .errors import ContainerAppsError, NotFoundError, TransportError, UnavailableError, UnknownOutcomeError, ValidationError
from .specs import (
    App,
    Autoscaling,
    Blueprint,
    Cell,
    Connection,
    Cron,
    Image,
    Job,
    MachineAutoscaling,
    Pod,
    Registry,
    Role,
    Route,
    Volume,
    Webhook,
    _wire_spec,
)
from .status import (
    AppStatus,
    CapacityRequest,
    CellStatus,
    ClusterResources,
    Delivery,
    Event,
    ExecResult,
    InstanceStatus,
    MachineStatus,
    Plan,
    PodStatus,
    Quantity,
    Revision,
    Token,
    VolumeStatus,
    _array,
    _integer,
    machine_status_of,
)
from .transport import ListResult, Transport, filtered, seg
from .units import is_valid_name, parse_duration

if TYPE_CHECKING:  # pragma: no cover
    from .cluster import Cluster

__all__ = [
    "ResourceHandle",
    "Collection",
    "BlueprintCollection",
    "CellHandle",
    "MachineHandle",
    "AppHandle",
    "PodHandle",
    "PodInstance",
    "VolumeHandle",
    "JobRun",
    "CronHandle",
    "Watch",
]

H = TypeVar("H", bound="ResourceHandle")
R = TypeVar("R")
StatusT = TypeVar("StatusT")

_READY_STATES = {"Ready", "Running"}
_TERMINAL_RUN = {"succeeded", "failed", "cancelled"}


def _timeout_s(timeout: Union[None, str, int, float]) -> Optional[float]:
    if timeout is None:
        return None
    try:
        return parse_duration(timeout)
    except ValidationError:
        raise ValidationError(f"bad timeout {timeout!r}") from None


def _deadline(timeout: Union[None, str, int, float]) -> Optional[float]:
    t = _timeout_s(timeout)
    return None if t is None else time.monotonic() + t


def _expired(deadline: Optional[float]) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _wait(check: Callable[[], Optional[R]], deadline: Optional[float],
          message: Callable[[], str], delay: float, growth: float = 1.0,
          is_closed: Optional[Callable[[], bool]] = None) -> R:
    if is_closed is not None and is_closed():
        raise TransportError("the cluster connection is closed")
    while not _expired(deadline):
        try:
            result = check()
        except (TransportError, UnavailableError, UnknownOutcomeError):
            if is_closed is not None and is_closed():
                raise
            result = None
        if result is not None:
            return result
        pause = delay if deadline is None else min(delay, max(0.0, deadline - time.monotonic()))
        time.sleep(pause)
        delay = min(delay * growth, 5.0)
    raise ContainerAppsError(message())


def _split_spec(data: Any) -> tuple[Dict[str, Any], Optional[int], Dict[str, Any]]:
    """(spec dict, generation, raw) from a resource answer, which is the spec itself or
    ``{"spec": ..., "generation": ..., ...}``."""
    if isinstance(data, dict):
        spec = data.get("spec")
        generation = data.get("generation")
        return spec if isinstance(spec, dict) else data, generation, data
    return {}, None, {}


def _written_version(data: Any, etag: Optional[int]) -> Optional[int]:
    if etag is not None:
        return etag
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, int) and not isinstance(version, bool) else None


class StrStatus(str, Generic[StatusT]):
    """A status word that is also callable: ``machine.status == "ready"`` and
    ``machine.status()`` (a fresh remote snapshot) both work."""

    _fetch: Callable[[], StatusT]

    def __new__(cls, value: str, fetch: Callable[[], StatusT]) -> "StrStatus[StatusT]":
        s = super().__new__(cls, value)
        s._fetch = fetch
        return s

    def __call__(self) -> StatusT:
        return self._fetch()


# ── generic resources ───────────────────────────────────────────────────────────────────


class ResourceHandle:
    """A named resource on the server. ``spec`` is the snapshot from the last answer."""

    spec_cls: Optional[Type[Any]] = None

    def __init__(self, cluster: "Cluster", path: str, name: str, data: Any = None,
                 spec: Any = None) -> None:
        self._cluster = cluster
        self._path = path
        self.name = name
        self.raw: Dict[str, Any] = {}
        self.generation: Optional[int] = None
        # The row's version (its ETag): what a conditional write sends in ``If-Match``. Every
        # committed change moves it, a scale included; ``generation`` is the rollout counter.
        self.version: Optional[int] = None
        self.spec = spec
        if data is not None:
            self._load(data)

    @property
    def _t(self) -> Transport:
        return self._cluster._transport

    def _load(self, data: Any) -> None:
        spec, gen, raw = _split_spec(data)
        self.raw = raw
        self.generation = gen if isinstance(gen, int) else self.generation
        ver = raw.get("version") if isinstance(raw, dict) else None
        self.version = ver if isinstance(ver, int) else self.version
        if self.spec_cls is not None and spec:
            try:
                self.spec = self.spec_cls.from_dict(spec)
            except (ValidationError, TypeError, ValueError):
                pass

    def refresh(self: H) -> H:
        self._load(self._t.get(self._path))
        return self

    def update(self, spec: Any) -> Any:
        data, etag = self._t.request_with_etag("PUT", self._path, _wire_spec(spec))
        self.spec = spec
        self.version = _written_version(data, etag)
        return Revision.from_dict(data) if isinstance(data, dict) and "revision" in data else None

    def delete(self) -> None:
        self._t.request("DELETE", self._path)

    def _action(self, verb: str, body: Any = None) -> Any:
        return self._t.request("POST", f"{self._path}:{verb}", body if body is not None else {})

    def _modify(self, change: Callable[[Any], None]) -> Any:
        """Conditionally replace the spec using the version attached to this handle."""
        if self.spec is None:
            self.refresh()
            if self.spec is None:
                raise NotFoundError(f"{self._path}: no spec in the answer")
        spec = copy(self.spec)
        change(spec)
        payload = _wire_spec(spec)
        if self.version is None:
            self.refresh()
            if self.version is None or self.spec is None:
                raise TransportError(f"{self._path}: no versioned spec in the answer")
            spec = copy(self.spec)
            change(spec)
            payload = _wire_spec(spec)
        data, etag = self._t.request_with_etag("PUT", self._path, payload, if_match=self.version)
        self.spec = spec
        if isinstance(data, dict) and isinstance(data.get("generation"), int):
            self.generation = data["generation"]
        # Older daemons require a refresh only when they omitted the new version.
        self.version = _written_version(data, etag)
        return data

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"


class Collection(Generic[H]):
    """``create(spec)``, ``list()``, ``get(name)``, ``update(name, spec)``, ``delete(name)``."""

    def __init__(self, cluster: "Cluster", base: str, spec_cls: Optional[Type[Any]],
                 handle_cls: Type[H] | Type[ResourceHandle] = ResourceHandle,
                 name_of: Callable[[Any], str] = lambda s: s.name) -> None:
        self._cluster = cluster
        self._base = base
        self._spec_cls = spec_cls
        self._handle_cls = cast(Type[H], handle_cls)
        self._name_of = name_of

    @property
    def _t(self) -> Transport:
        return self._cluster._transport

    def _path(self, name: Any) -> str:
        return f"{self._base}/{seg(name)}"

    def _handle(self, data: Any) -> H:
        spec, _, _ = _split_spec(data)
        name = spec.get("name") or (data.get("name") if isinstance(data, dict) else None)
        if not name and self._spec_cls is not None and spec:
            try:
                name = self._name_of(self._spec_cls.from_dict(spec))
            except (ValidationError, TypeError, ValueError):
                name = ""
        h = self._handle_cls(self._cluster, self._path(name or ""), str(name or ""))
        _load_with(h, data, self._spec_cls)
        return h

    def create(self, spec: Any) -> H:
        if self._spec_cls is not None and not isinstance(spec, self._spec_cls):
            raise ValidationError(f"expected a {self._spec_cls.__name__}, got {type(spec).__name__}")
        data, etag = self._t.request_with_etag("POST", self._base, _wire_spec(spec))
        name = self._name_of(spec)
        h = self._handle_cls(self._cluster, self._path(name), name, spec=spec)
        if isinstance(data, dict) and isinstance(data.get("generation"), int):
            h.generation = data["generation"]
        if isinstance(data, dict):
            h.raw = data
        h.version = _written_version(data, etag)
        return h

    def list(self, **filters: Any) -> ListResult[H]:
        return self._t.paginate(self._base, self._handle, filters)

    def get(self, name: str) -> H:
        return self._handle_at(name, self._t.get(self._path(name)))

    def _handle_at(self, name: str, data: Any) -> H:
        h = self._handle_cls(self._cluster, self._path(name), str(name))
        _load_with(h, data, self._spec_cls)
        return h

    def update(self, name: str, spec: Any) -> H:
        data, etag = self._t.request_with_etag("PUT", self._path(name), _wire_spec(spec))
        h = self._handle_cls(self._cluster, self._path(name), str(name), spec=spec)
        if isinstance(data, dict):
            h.raw = data
        h.version = _written_version(data, etag)
        return h

    def delete(self, name: str) -> None:
        self._t.request("DELETE", self._path(name))

    def __iter__(self) -> Iterator[H]:
        return iter(self.list())


def _load_with(h: ResourceHandle, data: Any, spec_cls: Optional[Type[Any]]) -> None:
    if h.spec_cls is None and spec_cls is not None:
        spec, gen, raw = _split_spec(data)
        h.raw = raw
        h.generation = gen if isinstance(gen, int) else None
        ver = raw.get("version") if isinstance(raw, dict) else None
        h.version = ver if isinstance(ver, int) else None
        try:
            h.spec = spec_cls.from_dict(spec) if spec else None
        except (ValidationError, TypeError, ValueError):
            h.spec = None
    else:
        h._load(data)


# ── blueprint ───────────────────────────────────────────────────────────────────────────


class BlueprintCollection:
    """``cluster.blueprint``: the committed blueprint and its history."""

    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster

    @property
    def _t(self) -> Transport:
        return self._cluster._transport

    def get(self) -> Blueprint:
        data = self._t.get("/v1/blueprint")
        if isinstance(data, dict) and isinstance(data.get("blueprint"), dict):
            data = data["blueprint"]
        if not isinstance(data, dict):
            raise TransportError("invalid blueprint in the server answer: expected an object")
        return Blueprint._from_response(data)

    def plan(self, blueprint: Blueprint) -> Plan:
        return Plan.from_dict(self._t.request("POST", "/v1/blueprint/plan", _wire_spec(blueprint)))

    def apply(self, blueprint: Blueprint, expected_revision: Optional[int] = None, prune: bool = False) -> Revision:
        params = {"prune": True} if prune else None
        data = self._t.request("PUT", "/v1/blueprint", _wire_spec(blueprint), params=params,
                               if_match=expected_revision)
        return Revision.from_dict(data)

    def history(self) -> ListResult[Revision]:
        return self._t.paginate("/v1/blueprint/history", Revision.from_dict)

    def _revision_blueprint(self, revision: int) -> Blueprint:
        for r in self.history():
            if r.revision == int(revision):
                bp = r.blueprint
                if bp is not None:
                    return bp
                break
        data = self._t.get(f"/v1/blueprint/history/{int(revision)}")
        rev = Revision.from_dict(data)
        bp = rev.blueprint
        if bp is None:
            raise NotFoundError(f"revision {revision} has no blueprint")
        return bp

    def diff(self, revision: Union[int, Revision]) -> Plan:
        """What rolling back to ``revision`` would change (a plan of its blueprint)."""
        number = int(revision)
        try:
            return Plan.from_dict(self._t.get(f"/v1/blueprint/diff/{number}"))
        except NotFoundError as error:
            if error.message != "no such route":
                raise
        return self.plan(self._revision_blueprint(number))

    def rollback(self, revision: Union[int, Revision], expected_revision: Optional[int] = None) -> Revision:
        data = self._t.request("POST", "/v1/blueprint/rollback", {"revision": int(revision)},
                               if_match=expected_revision)
        return Revision.from_dict(data)


# ── machines ────────────────────────────────────────────────────────────────────────────


class MachineHandle(ResourceHandle):
    """A machine. Machines are discovered (``nca join``), never created by the SDK."""

    def _load(self, data: Any) -> None:
        d = data if isinstance(data, dict) else {}
        self.raw = d
        candidate = d.get("info")
        info = candidate if isinstance(candidate, dict) else {}

        def pick(key: str, default: Any = None) -> Any:
            return d[key] if d.get(key) is not None else info.get(key, default)

        self.id = str(d.get("id", self.name))
        self.name = self.id
        self.hostname = pick("hostname")
        self.addresses = [str(address) for address in _array(pick("addresses"), "machine addresses")]
        self.cell = pick("cell")
        labels = pick("labels", {})
        if not isinstance(labels, dict):
            raise TransportError("invalid machine labels in the server answer: expected an object")
        self.labels = dict(labels)
        self.architecture = pick("architecture")
        self.operating_system = pick("operating_system")
        self.daemon_version = pick("daemon_version")
        self.capacity = Quantity.from_dict(pick("capacity"))
        self.allocatable = Quantity.from_dict(pick("allocatable"))
        self.allocated = Quantity.from_dict(d.get("allocated"))
        avail = d.get("available")
        self.available = Quantity.from_dict(avail) if avail is not None else Quantity(
            cpu=max(self.allocatable.cpu - self.allocated.cpu, 0.0),
            memory=max(self.allocatable.memory - self.allocated.memory, 0),
            disk=max(self.allocatable.disk - self.allocated.disk, 0),
            gpu=max(self.allocatable.gpu - self.allocated.gpu, 0),
        )
        self.last_seen = d.get("last_seen")
        self.status = StrStatus(machine_status_of(d), self._status)

    def _status(self) -> MachineStatus:
        return MachineStatus(self._t.get(self._path))

    def resources(self) -> ClusterResources:
        self.refresh()
        return ClusterResources(capacity=self.capacity, allocatable=self.allocatable,
                                allocated=self.allocated, available=self.available, raw=self.raw)

    def metrics(self) -> Dict[str, Any]:
        return self._t.get("/v1/metrics", machine=self.id) or {}

    @property
    def pods(self) -> "_InstanceView":
        return _InstanceView(self._cluster, lambda i: i.machine_id == self.id)

    def update_labels(self, labels: Dict[str, str]) -> None:
        self._action("label", {"labels": {str(k): str(v) for k, v in labels.items()}})
        self.labels = dict(labels)

    def cordon(self) -> None:
        self._action("cordon")

    def uncordon(self) -> None:
        self._action("uncordon")

    def drain(self, timeout: Union[None, str, int, float] = None) -> None:
        """Commits ``Draining``; with ``timeout``, waits until the machine holds no instance."""
        self._action("drain", {"timeout": timeout} if isinstance(timeout, str) else {})
        if timeout is None:
            return
        deadline = _deadline(timeout)
        while not _expired(deadline):
            if not any(True for _ in self.pods.list()):
                return
            time.sleep(1.0)
        raise TransportError(f"machine {self.id} still holds instances after {timeout}")

    def leave(self, force: bool = False) -> None:
        """Leaves the cluster. ``force`` asserts the machine is off or its containers stopped.
        Never terminates the VM."""
        self._action("leave", {"force": bool(force)})


class MachineCollection:
    def __init__(self, cluster: "Cluster", cell: Optional[str] = None) -> None:
        self._cluster = cluster
        self._cell = cell

    @property
    def _t(self) -> Transport:
        return self._cluster._transport

    def _handle(self, data: Any) -> MachineHandle:
        mid = str(data.get("id", "")) if isinstance(data, dict) else ""
        return MachineHandle(self._cluster, f"/v1/machines/{seg(mid)}", mid, data)

    def list(self, cell: Optional[str] = None, labels: Optional[Dict[str, str]] = None,
             status: Optional[str] = None) -> ListResult[MachineHandle]:
        cell = cell or self._cell

        def keep(m: MachineHandle) -> bool:
            if cell is not None and m.cell != cell:
                return False
            if labels and any(m.labels.get(k) != str(v) for k, v in labels.items()):
                return False
            return status is None or str(m.status) == status

        r = ListResult(self._t, "/v1/machines", self._handle,
                       {"cell": cell, "labels": labels, "status": status}, 100, keep)
        return r

    def get(self, id: str) -> MachineHandle:
        return MachineHandle(self._cluster, f"/v1/machines/{seg(id)}", str(id),
                             self._t.get(f"/v1/machines/{seg(id)}"))

    def invite(self, cell: Optional[str] = None, expires_in: Optional[str] = "15m",
               max_uses: Optional[int] = 1) -> Token:
        """A join token for ``sudo nca join --peer ... --token-stdin``."""
        return self._cluster.tokens.create("join", expires_in=expires_in, max_uses=max_uses, cell=cell)

    def wait_for(self, count: Optional[int] = None, status: str = "ready",
                 timeout: Union[None, str, int, float] = None) -> List[MachineHandle]:
        """Waits until ``count`` machines (all known machines when ``None``) have ``status``."""
        deadline = _deadline(timeout)
        received = 0
        ready = 0

        def find_machines() -> Optional[List[MachineHandle]]:
            nonlocal received, ready
            with self._t._before(deadline):
                machines = self.list().all()
            matching = [m for m in machines if str(m.status) == status]
            received, ready = len(machines), len(matching)
            if (count is None and machines and len(matching) == len(machines)) or (
                count is not None and len(matching) >= count
            ):
                return matching
            return None

        return _wait(find_machines, deadline,
                     lambda: f"timed out waiting for {count if count is not None else 'all'} machines {status!r}: "
                             f"{ready} of {received}", delay=1.0, is_closed=lambda: self._t.closed)

    def __iter__(self) -> Iterator[MachineHandle]:
        return iter(self.list())


# ── cells ───────────────────────────────────────────────────────────────────────────────


class CellHandle(ResourceHandle):
    spec_cls = Cell

    def status(self) -> CellStatus:
        return CellStatus(self._t.get(self._path + "/status"))

    def resources(self) -> ClusterResources:
        return ClusterResources.from_dict(self._t.get(self._path + "/resources"))

    def metrics(self) -> Dict[str, Any]:
        return self._t.get(self._path + "/metrics") or {}

    def drain(self) -> None:
        self._action("drain")

    @property
    def machines(self) -> MachineCollection:
        return MachineCollection(self._cluster, cell=self.name)

    @property
    def apps(self) -> "AppCollection":
        return AppCollection(self._cluster, cell=self.name)

    @property
    def pods(self) -> "_PodSpan":
        return _PodSpan(self._cluster, cell=self.name)


# ── apps, pods, instances ───────────────────────────────────────────────────────────────


class PodInstance:
    """One instance of a pod (``worker-0``). Attributes are a snapshot; methods are remote."""

    def __init__(self, cluster: "Cluster", app: str, pod: str, data: Dict[str, Any]) -> None:
        self._cluster = cluster
        self.raw = data
        inst = data.get("instance") or data.get("id") or ""
        parts = str(inst).split("/")
        ordinal = data.get("ordinal")
        if ordinal is None and len(parts) == 3 and parts[2].isdigit():
            ordinal = int(parts[2])
        if ordinal is None:
            tail = str(data.get("name", "")).rsplit("-", 1)[-1]
            ordinal = int(tail) if tail.isdigit() else 0
        self.app = app
        self.pod = pod
        self.ordinal = _integer(ordinal, "pod instance ordinal")
        self.id = f"{app}/{pod}/{self.ordinal}"
        self.name = str(data.get("name") or f"{pod}-{self.ordinal}")
        mid = data.get("machine_id", data.get("machine"))
        self.machine_id = None if mid is None else str(mid)
        self.cell = data.get("cell")
        self.ip = data.get("ip")
        self.generation = data.get("generation")
        self.image_digest = data.get("image_digest", data.get("digest"))
        self.status = StrStatus(str(data.get("status") or "Unknown"), self._status)

    @property
    def _t(self) -> Transport:
        return self._cluster._transport

    @property
    def _path(self) -> str:
        return f"/v1/apps/{seg(self.app)}/pods/{seg(self.pod)}/instances/{self.ordinal}"

    def _status(self) -> InstanceStatus:
        return InstanceStatus(self._t.get(self._path))

    def metrics(self) -> Dict[str, Any]:
        return self._t.get("/v1/metrics", instance=self.id) or {}

    def machine(self) -> MachineHandle:
        if not self.machine_id:
            raise NotFoundError(f"instance {self.id} is not placed on a machine")
        return self._cluster.machines.get(self.machine_id)

    def logs(self, follow: bool = False) -> Iterator[str]:
        """Log lines. With ``follow``, keeps streaming until the server ends the stream."""
        params = {"follow": True} if follow else None
        for raw in self._t.stream(self._path + "/logs", params, None if follow else self._t.timeout):
            yield _log_line(raw)

    def exec(self, command: Union[str, List[str]]) -> ExecResult:
        """Runs a command in the instance's container (should-ship)."""
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else [str(c) for c in command]
        return ExecResult.from_dict(self._t.request("POST", self._path + "/exec", {"command": argv}))

    def restart(self) -> None:
        self._t.request("POST", self._path + ":restart", {})

    def drain(self) -> None:
        self._t.request("POST", self._path + ":drain", {})

    def __repr__(self) -> str:
        return f"PodInstance({self.id!r}, status={str(self.status)!r})"


def _log_line(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return text
        if isinstance(obj, dict):
            for k in ("line", "message", "data", "log"):
                value = obj.get(k)
                if isinstance(value, str):
                    return value
    return text


class PodHandle(ResourceHandle):
    spec_cls = Pod

    def __init__(self, cluster: "Cluster", path: str, name: str, data: Any = None, spec: Any = None) -> None:
        super().__init__(cluster, path, name, data, spec)
        # path is /v1/apps/{app}/pods/{pod}
        parts = path.split("/")
        self.app = _unquote(parts[3]) if len(parts) > 3 else ""

    def scale(self, replicas: int) -> None:
        if isinstance(replicas, bool) or not isinstance(replicas, int) or not 0 <= replicas <= 2**32 - 1:
            raise ValidationError(f"replicas must be a non-negative integer, got {replicas!r}")
        if replicas and len(f"{self.name}-{replicas - 1}") > 63:
            raise ValidationError("pod name and replica ordinal exceed 63 characters")
        self._action("scale", {"replicas": replicas})

    def autoscale(self, policy: Optional[Autoscaling]) -> None:
        """Sets (or with ``None`` removes) the pod's autoscaling policy (should-ship)."""

        def change(p: Pod) -> None:
            p.autoscaling = policy

        self._modify(change)

    def update(self, spec: Optional[Pod] = None, *, image: Union[None, str, Image] = None, **fields: Any) -> Any:
        """``pod.update(image="nginx:1.27")`` changes fields of the committed spec, checked
        against the version read; ``pod.update(spec)`` replaces the whole spec."""
        if spec is not None:
            return super().update(spec)
        if image is not None:
            fields["image"] = str(image)
        unknown = [k for k in fields if not hasattr(Pod, k) and k not in Pod.__dataclass_fields__]
        if unknown or "name" in fields:
            raise ValidationError(f"cannot update pod field(s): {', '.join(unknown or ['name'])}")

        def change(p: Pod) -> None:
            for k, v in fields.items():
                setattr(p, k, v)

        return self._modify(change)

    def start(self) -> None:
        self._action("start")

    def stop(self) -> None:
        self._action("stop")

    def restart(self) -> None:
        self._action("restart")

    def rollback(self, revision: Optional[int] = None) -> Any:
        return self._action("rollback", {"revision": None if revision is None else int(revision)})

    def status(self) -> PodStatus:
        return PodStatus(self._t.get(self._path))

    def metrics(self) -> Dict[str, Any]:
        return self._t.get("/v1/metrics", app=self.app, pod=self.name) or {}

    def metrics_push(self, name: str, value: float) -> None:
        """Feeds ``Metric.custom(name, ...)`` (should-ship)."""
        self._t.request("POST", self._path + "/metrics", {"name": name, "value": float(value)})

    def instances(self) -> List[PodInstance]:
        r = self._t.paginate(self._path + "/instances",
                             lambda d: PodInstance(self._cluster, self.app, self.name, d if isinstance(d, dict) else {}))
        return r.all()


def _unquote(s: str) -> str:
    from urllib.parse import unquote

    return unquote(s)


class PodCollection(Collection[PodHandle]):
    def __init__(self, cluster: "Cluster", app: str) -> None:
        super().__init__(cluster, f"/v1/apps/{seg(app)}/pods", Pod, PodHandle)


class _PodSpan:
    """``cluster.pods``: pods across apps (``list()``), or one by ``"app/pod"``."""

    def __init__(self, cluster: "Cluster", cell: Optional[str] = None) -> None:
        self._cluster = cluster
        self._cell = cell

    def list(self) -> ListResult[PodHandle]:
        if self._cell:
            def handle(row: Any) -> PodHandle:
                if not isinstance(row, dict) or not isinstance(row.get("app"), str):
                    raise TransportError("cell pod answer has no owning app")
                return PodCollection(self._cluster, row["app"])._handle(row)

            return self._cluster._transport.paginate(f"/v1/cells/{seg(self._cell)}/pods", handle)

        def gen() -> Iterator[PodHandle]:
            for app in self._cluster.apps.list():
                yield from app.pods.list()

        return filtered(gen(), lambda _: True)

    def get(self, ref: str) -> PodHandle:
        app, sep, pod = ref.partition("/")
        if not sep:
            raise ValidationError("cluster.pods.get takes 'app/pod'")
        return PodCollection(self._cluster, app).get(pod)

    def __iter__(self) -> Iterator[PodHandle]:
        return iter(self.list())


class _InstanceView:
    """Instances across apps, filtered client-side (``machine.pods``, ``app.machines``)."""

    def __init__(self, cluster: "Cluster", keep: Callable[[PodInstance], bool], app: Optional[str] = None) -> None:
        self._cluster = cluster
        self._keep = keep
        self._app = app

    def list(self) -> ListResult[PodInstance]:
        def gen() -> Iterator[PodInstance]:
            apps = [self._cluster.apps.get(self._app)] if self._app else self._cluster.apps.list()
            for app in apps:
                for pod in app.pods.list():
                    yield from pod.instances()

        return filtered(gen(), self._keep)

    def __iter__(self) -> Iterator[PodInstance]:
        return iter(self.list())


class VolumeHandle(ResourceHandle):
    spec_cls = Volume

    def status(self) -> VolumeStatus:
        return VolumeStatus(self._t.get(self._path))

    def resize(self, size: str) -> None:
        def change(v: Volume) -> None:
            v.size = size

        self._modify(change)


class JobRun:
    """One run of a job (``app.jobs.create(job)``)."""

    def __init__(self, cluster: "Cluster", app: str, data: Any) -> None:
        self._cluster = cluster
        self.app = app
        self.raw: Dict[str, Any] = data if isinstance(data, dict) else {}
        self.id = str(self.raw.get("id", self.raw.get("run", "")))
        self.job = self.raw.get("job")

    @property
    def _path(self) -> str:
        return f"/v1/apps/{seg(self.app)}/jobs/{seg(self.id)}"

    @property
    def state(self) -> str:
        return str(self.raw.get("state", "pending")).lower()

    def status(self) -> "JobRun":
        self.raw = self._cluster._transport.get(self._path) or {}
        return self

    def logs(self) -> Iterator[str]:
        t = self._cluster._transport
        for raw in t.stream(self._path + "/logs", None, t.timeout):
            yield _log_line(raw)

    def cancel(self) -> None:
        self._cluster._transport.request("POST", self._path + ":cancel", {})

    def wait(self, timeout: Union[None, str, int, float] = None) -> "JobRun":
        """Polls until the run succeeded, failed or was cancelled."""
        deadline = _deadline(timeout)

        def completed() -> Optional[JobRun]:
            with self._cluster._transport._before(deadline):
                return self if self.status().state in _TERMINAL_RUN else None

        return _wait(completed, deadline, lambda: f"job run {self.id} still {self.state} after {timeout}",
                     delay=0.5, growth=1.5, is_closed=lambda: self._cluster._transport.closed)

    def __repr__(self) -> str:
        return f"JobRun({self.id!r}, state={self.state!r})"


class JobCollection:
    """``app.jobs``: runs of jobs. ``create(job)`` starts a run and returns its handle."""

    def __init__(self, cluster: "Cluster", app: str) -> None:
        self._cluster = cluster
        self._app = app
        self._base = f"/v1/apps/{seg(app)}/jobs"

    def create(self, job: Job) -> JobRun:
        if not isinstance(job, Job):
            raise ValidationError(f"expected a Job, got {type(job).__name__}")
        data = self._cluster._transport.request("POST", self._base, _wire_spec(job))
        return JobRun(self._cluster, self._app, data)

    def list(self) -> ListResult[JobRun]:
        """List retained runs. Older daemons only enumerate runs by a known job name,
        so they cannot list the full history once a job definition has been deleted."""
        path = f"/v1/apps/{seg(self._app)}/job-runs"

        def runs() -> Iterator[JobRun]:
            try:
                yield from self._cluster._transport.paginate(path, lambda d: JobRun(self._cluster, self._app, d))
            except NotFoundError as error:
                if error.status != 404 or error.message != 'no resource collection "job-runs"':
                    raise
                raise UnavailableError(
                    "listing all job runs requires a daemon with the app job-runs collection",
                    request_id=error.request_id,
                    status=error.status,
                ) from None

        return filtered(runs(), lambda _: True)

    def get(self, id: str) -> JobRun:
        return JobRun(self._cluster, self._app, self._cluster._transport.get(f"{self._base}/{seg(id)}"))

    def cancel(self, id: str) -> None:
        self._cluster._transport.request("POST", f"{self._base}/{seg(id)}:cancel", {})

    def __iter__(self) -> Iterator[JobRun]:
        return iter(self.list())


class CronHandle(ResourceHandle):
    spec_cls = Cron


class CronCollection(Collection[CronHandle]):
    def __init__(self, cluster: "Cluster", app: str) -> None:
        super().__init__(cluster, f"/v1/apps/{seg(app)}/crons", Cron, CronHandle)
        self._app = app

    def run(self, name: str) -> JobRun:
        """Starts a run now, outside the schedule."""
        return JobRun(self._cluster, self._app, self._t.request("POST", f"{self._path(name)}:run", {}))

    def pause(self, name: str) -> None:
        self._t.request("POST", f"{self._path(name)}:pause", {})

    def resume(self, name: str) -> None:
        self._t.request("POST", f"{self._path(name)}:resume", {})

    def history(self, name: str) -> List[JobRun]:
        return self._t.paginate(f"{self._path(name)}/history",
                                lambda d: JobRun(self._cluster, self._app, d)).all()


class ConnectionCollection(Collection[ResourceHandle]):
    def __init__(self, cluster: "Cluster") -> None:
        super().__init__(cluster, "/v1/connections", Connection, name_of=lambda connection: connection.id)

    @overload
    def delete(self, name: str) -> None: ...

    @overload
    def delete(self, *, id: str) -> None: ...

    def delete(self, name: Optional[str] = None, *, id: Optional[str] = None) -> None:
        # Retain the generic collection's original keyword for existing clients.
        if id is not None and name is not None:
            raise TypeError("delete() accepts one connection id")
        target = id if id is not None else name
        if target is None:
            raise TypeError("delete() requires a connection id")
        super().delete(target)


class _AppConnections:
    """``app.connections``: the cluster's connections whose source or target is this app."""

    def __init__(self, cluster: "Cluster", app: str) -> None:
        self._cluster = cluster
        self._app = app

    def _mine(self, h: ResourceHandle) -> bool:
        s = h.spec
        return s is not None and self._app in (s.source.split("/")[0], s.target.split("/")[0])

    def create(self, connection: Connection) -> ResourceHandle:
        return self._cluster.connections.create(connection)

    def list(self) -> ListResult[ResourceHandle]:
        return filtered(iter(self._cluster.connections.list()), self._mine)

    def get(self, id: str) -> ResourceHandle:
        return self._cluster.connections.get(id)

    def delete(self, id: str) -> None:
        self._cluster.connections.delete(id)

    def __iter__(self) -> Iterator[ResourceHandle]:
        return iter(self.list())


class AppHandle(ResourceHandle):
    spec_cls = App

    @property
    def pods(self) -> PodCollection:
        return PodCollection(self._cluster, self.name)

    @property
    def volumes(self) -> Collection[VolumeHandle]:
        return Collection(self._cluster, f"/v1/apps/{seg(self.name)}/volumes", Volume, VolumeHandle)

    @property
    def routes(self) -> Collection[ResourceHandle]:
        return Collection(self._cluster, f"/v1/apps/{seg(self.name)}/routes", Route)

    @property
    def connections(self) -> _AppConnections:
        return _AppConnections(self._cluster, self.name)

    @property
    def jobs(self) -> JobCollection:
        return JobCollection(self._cluster, self.name)

    @property
    def crons(self) -> CronCollection:
        return CronCollection(self._cluster, self.name)

    @property
    def machines(self) -> "_AppMachines":
        return _AppMachines(self._cluster, self.name)

    def status(self) -> AppStatus:
        return AppStatus(self._t.get(self._path))

    def resources(self) -> ClusterResources:
        return ClusterResources.from_dict(self._t.get("/v1/resources", app=self.name))

    def metrics(self) -> Dict[str, Any]:
        return self._t.get("/v1/metrics", app=self.name) or {}

    def start(self) -> None:
        self._action("start")

    def stop(self) -> None:
        self._action("stop")

    def restart(self) -> None:
        self._action("restart")


class _AppMachines:
    def __init__(self, cluster: "Cluster", app: str) -> None:
        self._cluster = cluster
        self._app = app

    def list(self) -> List[MachineHandle]:
        ids: List[str] = []
        for inst in _InstanceView(self._cluster, lambda i: i.machine_id is not None, app=self._app).list():
            if inst.machine_id and inst.machine_id not in ids:
                ids.append(inst.machine_id)
        return [self._cluster.machines.get(i) for i in ids]


class AppCollection(Collection[AppHandle]):
    def __init__(self, cluster: "Cluster", cell: Optional[str] = None) -> None:
        super().__init__(cluster, "/v1/apps", App, AppHandle)
        self._cell = cell

    def list(self, **filters: Any) -> ListResult[AppHandle]:
        if self._cell:
            requested_cell = filters.pop("cell", self._cell)
            if requested_cell != self._cell:
                raise ValidationError("a cell app collection cannot select another cell")
            return self._t.paginate(f"/v1/cells/{seg(self._cell)}/apps", self._handle, filters)
        return super().list(**filters)


class _ChildSpan(Generic[R]):
    """``cluster.routes`` / ``cluster.volumes``: one kind of app child across apps."""

    def __init__(self, cluster: "Cluster", kind: str) -> None:
        self._cluster = cluster
        self._kind = kind

    def _coll(self, app: str) -> Any:
        return getattr(self._cluster.apps._handle_at(app, {"name": app}), self._kind)

    def list(self) -> ListResult[R]:
        def gen() -> Iterator[R]:
            for app in self._cluster.apps.list():
                yield from cast(ListResult[R], self._coll(app.name).list())

        return filtered(gen(), lambda _: True)

    def _split(self, ref: str) -> tuple[str, str]:
        app, sep, name = ref.partition("/")
        if not sep:
            raise ValidationError(f"cluster.{self._kind} takes 'app/name'")
        return app, name

    def get(self, ref: str) -> R:
        app, name = self._split(ref)
        return cast(R, self._coll(app).get(name))

    def create(self, spec: Any) -> R:
        app = getattr(spec, "app", None)
        if not app:
            raise ValidationError(f"cluster.{self._kind}.create needs spec.app (or use app.{self._kind})")
        return cast(R, self._coll(app).create(spec))

    def delete(self, ref: str) -> None:
        app, name = self._split(ref)
        delete = getattr(self._coll(app), "delete", None)
        if not callable(delete):
            raise ValidationError(f"cluster.{self._kind} does not support deletion")
        delete(name)

    def __iter__(self) -> Iterator[R]:
        return iter(self.list())


# ── registries, images ──────────────────────────────────────────────────────────────────


class RegistryCollection(Collection[ResourceHandle]):
    def __init__(self, cluster: "Cluster") -> None:
        super().__init__(cluster, "/v1/registries", Registry)

    def test(self, name: str) -> Dict[str, Any]:
        """Checks that the cluster can log in to the registry."""
        return self._t.request("POST", f"{self._path(name)}:test", {}) or {}


class ImageCollection:
    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster

    def resolve(self, image: Union[str, Image]) -> Image:
        """Tag to digest, as the cluster resolves it."""
        img = image if isinstance(image, Image) else Image(str(image))
        data = self._cluster._transport.request("POST", "/v1/images:resolve", {"image": img.ref}) or {}
        digest = data.get("digest") if isinstance(data, dict) else None
        if isinstance(data, dict) and isinstance(data.get("image"), str) and "@" in data["image"]:
            return Image(data["image"])
        if not digest:
            raise NotFoundError(f"no digest for {img.ref}")
        return img.with_digest(str(digest))


# ── events ──────────────────────────────────────────────────────────────────────────────


class Watch:
    """The event stream of ``cluster.watch``: a blocking iterator that is also usable with
    ``async for``. It reconnects from its last cursor (to any endpoint) after a broken
    stream, so no event is skipped; a cursor older than the kept log raises ``NotFoundError``."""

    IDLE = 300.0

    def __init__(self, cluster: "Cluster", events: Optional[List[str]], cursor: Optional[int]) -> None:
        self._cluster = cluster
        self._types = list(events) if events else None
        self.cursor = cursor
        self._it: Optional[Iterator[bytes]] = None
        self._closed = False
        self._failures = 0

    def __iter__(self) -> "Watch":
        return self

    def __next__(self) -> Event:
        while True:
            if self._closed:
                raise StopIteration
            if self._cluster._transport.closed:
                self.close()
                raise TransportError("the cluster connection is closed")
            if self._it is None:
                params: Dict[str, Any] = {"follow": True, "types": self._types, "cursor": self.cursor}
                try:
                    self._it = self._cluster._transport.stream("/v1/events", params, self.IDLE)
                except TransportError:
                    if self._cluster._transport.closed:
                        raise
                    self._backoff()
                    continue
            try:
                line = next(self._it)
            except StopIteration:
                self._it = None  # server closed the stream: resume from the cursor
                self._backoff()
                continue
            except TransportError:
                self._it = None
                if self._cluster._transport.closed:
                    raise
                self._backoff()
                continue
            self._failures = 0
            try:
                obj = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(obj, dict) or ("seq" not in obj and "id" not in obj and "cursor" not in obj):
                continue  # keepalive or unknown line
            ev = Event.from_dict(obj)
            self.cursor = ev.cursor
            return ev

    def _backoff(self) -> None:
        self._failures += 1
        if self._failures > 30:
            raise TransportError("event stream: no endpoint answered after repeated retries")
        time.sleep(min(0.2 * (2 ** min(self._failures, 5)), 5.0))

    def close(self) -> None:
        self._closed = True
        it, self._it = self._it, None
        if it is not None and hasattr(it, "close"):
            it.close()

    def __enter__(self) -> "Watch":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __aiter__(self) -> "Watch":
        return self

    async def __anext__(self) -> Event:
        import asyncio

        loop = asyncio.get_running_loop()
        def step() -> Optional[Event]:
            try:
                return next(self)
            except StopIteration:
                return None

        ev = await loop.run_in_executor(None, step)
        if ev is None:
            raise StopAsyncIteration
        return ev


class EventCollection:
    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster

    def list(self, types: Optional[List[str]] = None, cursor: Optional[int] = None) -> ListResult[Event]:
        return self._cluster._transport.paginate("/v1/events", Event.from_dict, {"types": types, "cursor": cursor})

    def watch(self, events: Optional[List[str]] = None, cursor: Optional[int] = None) -> Watch:
        return Watch(self._cluster, events, cursor)

    def __iter__(self) -> Iterator[Event]:
        return iter(self.list())


class WebhookCollection(Collection[ResourceHandle]):
    """Cluster webhooks (should-ship)."""

    def __init__(self, cluster: "Cluster") -> None:
        super().__init__(cluster, "/v1/webhooks", Webhook)

    def test(self, name: str) -> Dict[str, Any]:
        return self._t.request("POST", f"{self._path(name)}:test", {}) or {}

    def deliveries(self, name: str) -> ListResult[Delivery]:
        return self._t.paginate(f"{self._path(name)}/deliveries", Delivery)


# ── autoscaling ─────────────────────────────────────────────────────────────────────────


class CapacityRequests:
    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster
        self._base = "/v1/autoscaling/requests"

    def list(self) -> ListResult[CapacityRequest]:
        return self._cluster._transport.paginate(self._base, CapacityRequest)

    def get(self, id: str) -> CapacityRequest:
        return CapacityRequest(self._cluster._transport.get(f"{self._base}/{seg(id)}"))

    def acknowledge(self, id: str) -> None:
        self._cluster._transport.request("POST", f"{self._base}/{seg(id)}:acknowledge", {})

    def fail(self, id: str, reason: str) -> None:
        self._cluster._transport.request("POST", f"{self._base}/{seg(id)}:fail", {"reason": str(reason)})


class AutoscalingCollection(Collection[ResourceHandle]):
    """Machine autoscaling (should-ship)."""

    def __init__(self, cluster: "Cluster") -> None:
        super().__init__(cluster, "/v1/autoscaling", MachineAutoscaling)
        self.requests = CapacityRequests(cluster)

    def pause(self, name: str) -> None:
        self._t.request("POST", f"{self._path(name)}:pause", {})

    def resume(self, name: str) -> None:
        self._t.request("POST", f"{self._path(name)}:resume", {})


# ── auth ────────────────────────────────────────────────────────────────────────────────


class SecretCollection:
    """Secret values go in and never come back: ``list()`` returns :class:`Secret` references."""

    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster

    def set(self, name: str, value: str) -> Secret:
        if not isinstance(value, str):
            raise ValidationError("a secret value is a string")
        self._cluster._transport.request("PUT", f"/v1/secrets/{seg(name)}", {"name": name, "value": value})
        return Secret(name)

    def rotate(self, name: str, value: str) -> Secret:
        """A new version; every pod that references it rolls out a new generation."""
        return self.set(name, value)

    def list(self) -> ListResult[Secret]:
        return self._cluster._transport.paginate("/v1/secrets", Secret.from_dict)

    def get(self, name: str) -> Secret:
        return Secret.from_dict(self._cluster._transport.get(f"/v1/secrets/{seg(name)}"))

    def delete(self, name: str) -> None:
        self._cluster._transport.request("DELETE", f"/v1/secrets/{seg(name)}")

    def __iter__(self) -> Iterator[Secret]:
        return iter(self.list())


class TokenCollection:
    def __init__(self, cluster: "Cluster") -> None:
        self._cluster = cluster

    def create(self, scope: str, expires_in: Optional[str] = None, max_uses: Optional[int] = None,
               cell: Optional[str] = None) -> Token:
        """Create an ``admin``, ``read``, ``join``, ``join-control-plane`` or custom-role token.

        The secret is shown once in ``token.token``.
        """
        if not is_valid_name(scope):
            raise ValidationError("bad token scope")
        if expires_in is not None:
            _timeout_s(expires_in)
        body: Dict[str, Any] = {"scope": scope, "expires_in": expires_in, "max_uses": max_uses}
        if cell is not None:
            body["cell"] = cell
        return Token.from_dict(self._cluster._transport.request("POST", "/v1/tokens", body))

    def list(self) -> ListResult[Token]:
        return self._cluster._transport.paginate("/v1/tokens", Token.from_dict)

    def revoke(self, id: str) -> None:
        self._cluster._transport.request("DELETE", f"/v1/tokens/{seg(id)}")

    def __iter__(self) -> Iterator[Token]:
        return iter(self.list())
