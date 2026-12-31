"""Read-only results the cluster returns (plan: "Shared result types" of ``cluster.md`` and the
"Result types" of each module; wire: ``docs/api/v3.md``).

Every class is a frozen snapshot: no field reads the network. Timestamps are timezone-aware UTC
``datetime`` (integer Unix milliseconds on the wire) and dates are ``datetime.date``.

Each class reads its wire JSON with the private ``Cls._from_wire(data)``. Fields a newer server
adds are ignored, and an enumeration value this SDK does not know is kept as the string the
server sent. A missing non-nullable field, or a field of the wrong type, raises
:class:`~nabedra_container_apps.TransportError` with code ``"invalid_response"`` (a malformed
answer, like one that is not JSON) whose message and ``path`` name the field; a nullable field
that is missing reads as ``None``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, Self, cast

from ._units import _EPOCH, JSON, datetime_from_ms, format_duration
from .errors import ContainerAppsError, ValidationError, _malformed_answer
from .specs import Secret

__all__ = [
    "PodState",
    "MachineState",
    "RunState",
    "DeploymentAction",
    "DeploymentState",
    "RolloutState",
    "TokenScope",
    "Quantity",
    "ClusterResources",
    "ClusterStatus",
    "Metrics",
    "Log",
    "CheckResult",
    "AppStatus",
    "RolloutStatus",
    "RolloutVersion",
    "Pod",
    "Machine",
    "VolumeStatus",
    "JobRun",
    "Source",
    "Delivery",
    "SecretInfo",
    "MachineScaleStatus",
    "ZoneSpread",
    "UpdateStatus",
    "UpdateCheck",
    "MachineUpdate",
    "Link",
    "Certificate",
    "Token",
    "UsageRow",
    "Held",
    "UsageRecord",
    "UsageBatch",
    "UsageStatus",
    "Quota",
    "Revision",
    "Change",
    "DeploymentStatus",
]

PodState = Literal["pending", "pulling", "starting", "running", "ready", "draining", "stopped", "failed", "unknown"]
MachineState = Literal["joining", "active", "suspect", "unreachable", "draining", "left"]
RunState = Literal["pending", "running", "succeeded", "failed", "cancelled", "skipped", "unknown"]
DeploymentAction = Literal["created", "updated", "unchanged", "restarted"]
DeploymentState = Literal["pending", "rolling_out", "ready", "failed", "superseded", "stopped"]
RolloutState = Literal["starting", "waiting", "kept"]
TokenScope = Literal[
    "admin", "read", "infrastructure", "deploy", "billing", "sandbox", "join-as-worker", "join-as-controller", "join-auto"
]

# ``AppStatus.state`` (admin API v3): the deployment states of the app's current generation
# (never ``superseded``) plus ``degraded`` (decision 47). A deployment's own state is a
# ``DeploymentState`` and is never ``degraded``.
_AppState = Literal["pending", "rolling_out", "ready", "failed", "stopped", "degraded"]
_RaftRole = Literal["leader", "follower", "learner"]
_VolumeState = Literal[
    "pending", "creating", "attaching", "available", "detaching", "detached",
    "resizing", "retained", "deleting", "failed", "unknown",
]  # fmt: skip

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _malformed(what: str, path: str, reason: str) -> ContainerAppsError:
    where = f"{path}: " if path else ""
    return _malformed_answer(f"the cluster sent a malformed {what}: {where}{reason}", path=path or None)


def _as_float(value: object) -> float | None:
    """A JSON number as a finite ``float``; ``None`` for anything else, including an integer too
    large for a float (``float()`` would raise ``OverflowError``)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


_OPT_TEXT = (str, type(None))  # the types JSON decodes a nullable string field to


class _Wire:
    """One JSON object of an answer, read field by field with paths for errors."""

    def __init__(self, data: object, path: str, what: str) -> None:
        if not isinstance(data, dict):
            raise _malformed(what, path, "expected a JSON object")
        self._data: dict[str, Any] = data
        self.path = path
        self.what = what

    def at(self, name: str) -> str:
        return f"{self.path}.{name}" if self.path else name

    def _bad(self, name: str, reason: str) -> ContainerAppsError:
        return _malformed(self.what, self.at(name), reason)

    def _need(self, name: str) -> Any:
        if name not in self._data:
            raise self._bad(name, "is missing")
        value = self._data[name]
        if value is None:
            raise self._bad(name, "must not be null")
        return value

    def raw(self, name: str) -> Any:
        return self._data.get(name)

    def sub(self, name: str) -> Any:
        """A nested object's JSON, for its own ``_from_wire``; missing or null is an error."""
        return self._need(name)

    def text(self, name: str) -> str:
        value = self._need(name)
        if not isinstance(value, str):
            raise self._bad(name, "must be a string")
        return value

    def opt_text(self, name: str) -> str | None:
        return None if self._data.get(name) is None else self.text(name)

    def integer(self, name: str) -> int:
        value = self._need(name)
        if not isinstance(value, int) or isinstance(value, bool):
            raise self._bad(name, "must be an integer")
        return value

    def opt_integer(self, name: str) -> int | None:
        return None if self._data.get(name) is None else self.integer(name)

    def count(self, name: str, *, default: int = 0) -> int:
        if name not in self._data:
            return default
        value = self.integer(name)
        if value < 0:
            raise self._bad(name, "must be nonnegative")
        return value

    def number(self, name: str) -> float:
        value = _as_float(self._need(name))
        if value is None:
            raise self._bad(name, "must be a finite number")
        return value

    def opt_number(self, name: str) -> float | None:
        return None if self._data.get(name) is None else self.number(name)

    def flag(self, name: str) -> bool:
        value = self._need(name)
        if not isinstance(value, bool):
            raise self._bad(name, "must be true or false")
        return value

    def optional_flag(self, name: str) -> bool:
        return self._data.get(name) is not None and self.flag(name)

    def time(self, name: str) -> datetime:
        value = self._need(name)
        try:
            return datetime_from_ms(value)
        except ValidationError as error:
            raise self._bad(name, error.message) from None

    def opt_time(self, name: str) -> datetime | None:
        return None if self._data.get(name) is None else self.time(name)

    def opt_day(self, name: str) -> date | None:
        value = self._data.get(name)
        if value is None:
            return None
        if not isinstance(value, str) or _DATE.fullmatch(value) is None:
            raise self._bad(name, "must be a date \"YYYY-MM-DD\"")
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise self._bad(name, "must be a date \"YYYY-MM-DD\"") from None

    def obj(self, name: str) -> JSON:
        value = self._need(name)
        if not isinstance(value, dict):
            raise self._bad(name, "must be a JSON object")
        return dict(value)

    def texts(self, name: str) -> list[str]:
        value = self._need(name)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise self._bad(name, "must be a list of strings")
        return list(value)

    def items(self, name: str) -> list[Any]:
        value = self._need(name)
        if not isinstance(value, list):
            raise self._bad(name, "must be a list")
        return list(value)

    def text_map(self, name: str) -> dict[str, str]:
        value = self.obj(name)
        if not all(isinstance(item, str) for item in value.values()):
            raise self._bad(name, "must map strings to strings")
        return value

    def opt_text_map(self, name: str) -> dict[str, str | None]:
        value = self.obj(name)
        if not all(item is None or isinstance(item, str) for item in value.values()):
            raise self._bad(name, "must map strings to strings or null")
        return value

    def number_map(self, name: str) -> dict[str, float]:
        value = self.obj(name)
        numbers: dict[str, float] = {}
        for key, item in value.items():
            number = _as_float(item)
            if number is None:
                raise self._bad(name, "must map names to finite numbers")
            numbers[key] = number
        return numbers

    def integer_map(self, name: str) -> dict[str, int]:
        value = self.obj(name)
        if not all(isinstance(item, int) and not isinstance(item, bool) for item in value.values()):
            raise self._bad(name, "must map names to integers")
        return value


# ── capacity and cluster ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Quantity:
    """Measured capacity: CPU in cores, memory and disk in bytes (negative in ``available`` when a
    machine is overcommitted)."""

    cpu: float
    memory: int
    disk: int

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Quantity")
        return cls(cpu=wire.number("cpu"), memory=wire.integer("memory"), disk=wire.integer("disk"))


@dataclass(frozen=True)
class ClusterResources:
    """Capacity accounting from measured machine resources."""

    capacity: Quantity
    allocatable: Quantity
    allocated: Quantity
    available: Quantity
    responder_reserved: Quantity | None = None
    responder_allocated: Quantity | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "ClusterResources")
        return cls(
            capacity=Quantity._from_wire(wire.sub("capacity"), path=wire.at("capacity")),
            allocatable=Quantity._from_wire(wire.sub("allocatable"), path=wire.at("allocatable")),
            allocated=Quantity._from_wire(wire.sub("allocated"), path=wire.at("allocated")),
            available=Quantity._from_wire(wire.sub("available"), path=wire.at("available")),
            responder_reserved=None if wire.raw("responder_reserved") is None else Quantity._from_wire(
                wire.sub("responder_reserved"), path=wire.at("responder_reserved")),
            responder_allocated=None if wire.raw("responder_allocated") is None else Quantity._from_wire(
                wire.sub("responder_allocated"), path=wire.at("responder_allocated")),
        )


@dataclass(frozen=True)
class ClusterStatus:
    """Logical cluster health. Revision counts committed changes to desired state.
    Conditional operations use the fetched resource's own version.

    ``voter_addresses`` is where each voting controller is reached (``host:port``), by its
    machine ID. Other machines join at any of them. When an older controller omits voter
    details, ``voters_current`` counts those IDs, the other counts are zero and
    ``voter_action`` is ``"unknown"``."""

    id: str
    name: str
    revision: int
    leader_id: str | None
    voter_ids: list[str]
    voter_addresses: dict[str, str]
    quorum_available: bool
    machine_count: int
    app_count: int
    pod_count: int
    voters_ready: int = 0
    voters_current: int = 0
    voters_target: int = 0
    voter_zones: int = 0
    voter_action: str = "unknown"
    voter_blocker: str | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "ClusterStatus")
        voters = wire.texts("voter_ids")
        return cls(
            id=wire.text("id"),
            name=wire.text("name"),
            revision=wire.integer("revision"),
            leader_id=wire.opt_text("leader_id"),
            voter_ids=voters,
            voter_addresses=wire.text_map("voter_addresses"),
            quorum_available=wire.flag("quorum_available"),
            machine_count=wire.integer("machine_count"),
            app_count=wire.integer("app_count"),
            pod_count=wire.integer("pod_count"),
            voters_ready=wire.count("voters_ready"),
            voters_current=wire.count("voters_current", default=len(voters)),
            voters_target=wire.count("voters_target"),
            voter_zones=wire.count("voter_zones"),
            voter_action=wire.text("voter_action") if "voter_action" in data else "unknown",
            voter_blocker=wire.opt_text("voter_blocker"),
        )


@dataclass(frozen=True)
class Metrics:
    """Observed usage: CPU in cores, memory in bytes, named custom metrics.

    ``timestamp`` is the time of the newest sample the reading contains (a usage sample or a
    custom value), or the time of the read when it contains none.
    """

    timestamp: datetime
    cpu_usage: float | None
    memory_usage: int | None
    custom: dict[str, float]

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Metrics")
        return cls(
            timestamp=wire.time("timestamp"),
            cpu_usage=wire.opt_number("cpu_usage"),
            memory_usage=wire.opt_integer("memory_usage"),
            custom=wire.number_map("custom"),
        )


# The time of the last log record read, which the next records often share (a datetime is
# immutable): one tuple, so a thread reads a pair that belongs together.
_last_log_time: tuple[int, datetime] = (0, _EPOCH)


def _log_time(ms: int) -> datetime:
    """``datetime_from_ms(ms)`` of an int; raises ``OverflowError`` when it is out of range."""
    global _last_log_time
    last = _last_log_time
    if last[0] == ms:
        return last[1]
    at = _EPOCH + timedelta(0, 0, 0, ms)
    _last_log_time = (ms, at)
    return at


@dataclass(frozen=True)
class Log:
    """One best-effort log record. A stream name this SDK does not know reads as ``"unknown"``.

    ``message`` is the line without its terminator (``\\n`` or ``\\r\\n``); bytes the container
    wrote that are not UTF-8 read as U+FFFD."""

    timestamp: datetime | None
    app_id: str | None
    pod_id: str | None
    stream: Literal["stdout", "stderr", "unknown"]
    message: str
    job_id: str | None = None
    run_id: str | None = None
    attempt: int | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        # A log stream yields tens of thousands of records a second: a record whose fields all
        # pass the checks of the field-by-field read below, inlined here, is built directly,
        # with as few new objects as it takes (no keyword call, the time shared with the record
        # before when it is the same millisecond); any other record takes that read, which raises
        # the error naming the field.
        if type(data) is dict:
            ms, sent, message = data.get("timestamp"), data.get("stream"), data.get("message")
            app_id, pod_id, attempt = data.get("app_id"), data.get("pod_id"), data.get("attempt")
            job_id, run_id = data.get("job_id"), data.get("run_id")
            if (
                type(message) is str
                and (ms is None or type(ms) is int)
                and (attempt is None or type(attempt) is int)
                and type(sent) in _OPT_TEXT
                and type(app_id) in _OPT_TEXT
                and type(pod_id) in _OPT_TEXT
                and type(job_id) in _OPT_TEXT
                and type(run_id) in _OPT_TEXT
            ):
                try:
                    timestamp = None if ms is None else _log_time(ms)
                except OverflowError:
                    pass
                else:
                    if message.endswith("\n"):
                        message = message[:-2] if message.endswith("\r\n") else message[:-1]
                    source: Literal["stdout", "stderr", "unknown"] = (
                        "stdout" if sent == "stdout" else "stderr" if sent == "stderr" else "unknown"
                    )
                    return cls(timestamp, app_id, pod_id, source, message, job_id, run_id, attempt)
        wire = _Wire(data, path, "Log")
        sent = wire.opt_text("stream")
        stream: Literal["stdout", "stderr", "unknown"] = (
            "stdout" if sent == "stdout" else "stderr" if sent == "stderr" else "unknown"
        )
        message = wire.text("message")
        # One line terminator, if the server left it on (PYCOR-019: a message has none).
        if message.endswith("\r\n"):
            message = message[:-2]
        elif message.endswith("\n"):
            message = message[:-1]
        return cls(
            timestamp=wire.opt_time("timestamp"),
            app_id=wire.opt_text("app_id"),
            pod_id=wire.opt_text("pod_id"),
            stream=stream,
            job_id=wire.opt_text("job_id"),
            run_id=wire.opt_text("run_id"),
            attempt=wire.opt_integer("attempt"),
            message=message,
        )


@dataclass(frozen=True)
class CheckResult:
    """Result of a connectivity or authentication check."""

    ok: bool
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "CheckResult")
        return cls(ok=wire.flag("ok"), message=wire.opt_text("message"))


# ── apps and pods ──────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RouteCertificate:
    """The certificate of one HTTPS route: ``route`` is its ID (``"example.com/"``); the others are
    as in ``Certificate``. ``expires_at`` is of the certificate served now, if there is one."""

    route: str
    kind: str
    state: str
    reason: str | None
    expires_at: datetime | None
    next_try: datetime | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "RouteCertificate")
        return cls(
            route=wire.text("route"),
            kind=wire.text("kind"),
            state=wire.text("state"),
            reason=wire.opt_text("reason"),
            expires_at=wire.opt_time("expires_at"),
            next_try=wire.opt_time("next_try"),
        )


@dataclass(frozen=True)
class RolloutVersion:
    """One of the two versions of a rollout. ``requests`` were answered by it since the rollout
    began, and ``errors`` of them broke: no answer, or a status from 500 to 599."""

    revision: int
    images: list[str]
    pods: int
    ready_pods: int
    requests: int
    errors: int

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "RolloutVersion")
        return cls(
            revision=wire.integer("revision"),
            images=wire.texts("images"),
            pods=wire.integer("pods"),
            ready_pods=wire.integer("ready_pods"),
            requests=wire.integer("requests"),
            errors=wire.integer("errors"),
        )


@dataclass(frozen=True)
class RolloutStatus:
    """How far the new version of an app is on its way to all visitors (see ``Rollout``).

    ``state``: ``"starting"`` (the pods of this step are not ready yet), ``"waiting"`` (``share``
    percent of the visitors have the new version) or ``"kept"`` (everybody has it, and the version
    before stays ready until ``kept_until``). A state this SDK does not know is kept as the string
    the server sent. ``next`` is the share after this one, ``None`` at 100, and ``next_at`` is when
    it comes, ``None`` while it waits for ``apps.promote``. ``preview`` is a link that opens the
    new version whatever the share is, and is worth nothing once the rollout is over. Whoever has
    it can open the app's new version, so ``repr`` leaves it out.
    """

    state: RolloutState
    share: int
    next: int | None
    next_at: datetime | None
    new: RolloutVersion
    old: RolloutVersion
    preview: str | None = field(repr=False)
    kept_until: datetime | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "RolloutStatus")
        return cls(
            state=cast(RolloutState, wire.text("state")),
            share=wire.integer("share"),
            next=wire.opt_integer("next"),
            next_at=wire.opt_time("next_at"),
            new=RolloutVersion._from_wire(wire.sub("new"), path=wire.at("new")),
            old=RolloutVersion._from_wire(wire.sub("old"), path=wire.at("old")),
            preview=wire.opt_text("preview"),
            kept_until=wire.opt_time("kept_until"),
        )


@dataclass(frozen=True)
class AppStatus:
    """An app's reconciliation state for its current generation.

    ``state`` is one of ``"pending"`` (no pod of the generation placed yet), ``"rolling_out"``,
    ``"ready"``, ``"failed"`` (the rollout failed), ``"stopped"`` or ``"degraded"``: the
    generation has rolled out, but fewer pods than desired are ready on reachable machines (a
    pod failed, or its machine is unreachable or gone); ``message`` says how many are ready and
    why. ``degraded`` lasts until every slot has a ready pod again. A state this SDK does not
    know is kept as the string the server sent. In ``DeploymentStatus.apps`` each entry's
    ``state`` is this app state, while the deployment's own ``state`` follows the committed
    readiness of its generation: a deployment that reached ``"ready"`` stays ``"ready"`` when one
    of its apps later turns ``"degraded"``, and ``Deployment.wait_ready`` returns it.

    ``certificates`` has the certificate of each HTTPS route (only in ``cluster.apps.status``);
    no ``state`` and no ``wait_ready`` waits for one.

    ``rollout`` says how far a new version is, while the steps of a ``Rollout`` run and while the
    version before is kept after them. Otherwise it is ``None``.
    """

    id: str
    max_runtime: str | None
    started_at: datetime | None
    expires_at: datetime | None
    reason: str | None
    revision: int
    generation: int
    desired_pods: int
    ready_pods: int
    running_pods: int
    pending_pods: int
    stopped: bool
    state: _AppState
    message: str | None
    certificates: tuple[RouteCertificate, ...] = ()
    rollout: RolloutStatus | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "AppStatus")
        duration = wire.opt_integer("max_runtime")
        if duration is not None and duration <= 0:
            raise wire._bad("max_runtime", "must be positive")
        return cls(
            id=wire.text("app_id"),
            max_runtime=None if duration is None else format_duration(duration),
            started_at=wire.opt_time("started_at"),
            expires_at=wire.opt_time("expires_at"),
            reason=wire.opt_text("reason"),
            revision=wire.integer("revision"),
            generation=wire.integer("generation"),
            desired_pods=wire.integer("desired_pods"),
            ready_pods=wire.integer("ready_pods"),
            running_pods=wire.integer("running_pods"),
            pending_pods=wire.integer("pending_pods"),
            stopped=wire.flag("stopped"),
            state=cast(_AppState, wire.text("state")),
            message=wire.opt_text("message"),
            certificates=tuple(
                RouteCertificate._from_wire(item, path=f"certificates[{index}]")
                for index, item in enumerate(wire.raw("certificates") or ())
            ),
            rollout=None if wire.raw("rollout") is None else RolloutStatus._from_wire(
                wire.sub("rollout"), path=wire.at("rollout")),
        )


@dataclass(frozen=True)
class Source:
    """An incoming grant on the target app's primary port."""

    kind: Literal["app", "job"]
    id: str
    protocol: Literal["tcp", "udp"]

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Source")
        return cls(cast(Literal["app", "job"], wire.text("kind")), wire.text("id"),
                   cast(Literal["tcp", "udp"], wire.text("protocol")))


@dataclass(frozen=True)
class Pod:
    """An app replica or job attempt with its own effective resource limits. ``max_cpu`` and
    ``max_memory`` are ``None`` for a pod without that maximum."""

    id: str
    app_id: str | None
    slot: int | None
    job_id: str | None
    run_id: str | None
    reserved_cpu: float
    max_cpu: float | None
    reserved_memory: int
    max_memory: int | None
    machine_id: str | None
    generation: int
    image: str
    state: PodState
    ready: bool
    addresses: list[str]
    created_at: datetime
    message: str | None
    cpu_usage: float | None
    memory_usage: int | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Pod")
        return cls(
            id=wire.text("id"),
            app_id=wire.opt_text("app_id"),
            slot=wire.opt_integer("slot"),
            job_id=wire.opt_text("job_id"),
            run_id=wire.opt_text("run_id"),
            reserved_cpu=wire.number("reserved_cpu"),
            max_cpu=None if wire.optional_flag("unlimited_cpu") else wire.number("max_cpu"),
            reserved_memory=wire.integer("reserved_memory"),
            max_memory=None if wire.optional_flag("unlimited_memory") else wire.integer("max_memory"),
            machine_id=wire.opt_text("machine_id"),
            generation=wire.integer("generation"),
            image=wire.text("image"),
            state=cast(PodState, wire.text("state")),
            ready=wire.flag("ready"),
            addresses=wire.texts("addresses"),
            created_at=wire.time("created_at"),
            message=wire.opt_text("message"),
            cpu_usage=wire.opt_number("cpu_usage"),
            memory_usage=wire.opt_integer("memory_usage"),
        )


# ── machines and volumes ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Machine:
    """An enrolled host: identity, cloud metadata, labels, state and measured resources."""

    id: str
    address: str
    role: Literal["worker", "controller"]
    raft_role: Literal["leader", "follower", "learner"] | None
    ingress: bool
    zone: str | None
    cloud: str | None
    instance_id: str | None
    instance_type: str | None
    labels: dict[str, str]
    architecture: str
    daemon_version: str
    state: MachineState
    idle_since: datetime | None
    last_seen: datetime | None
    resources: ClusterResources
    #: Ingress diagnostics such as a conflict on port 80 or 443.
    ingress_note: str | None = None
    #: The enrollment constraint, distinct from the role the machine has today.
    constraint: Literal["auto", "worker", "controller"] = "worker"
    voter: bool = False
    sandboxes: str | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Machine")
        role = wire.text("role")
        raft_role = wire.opt_text("raft_role")
        constraint = wire.text("constraint") if "constraint" in data else role
        if constraint not in ("auto", "worker", "controller"):
            raise _malformed("Machine", wire.at("constraint"), "expected auto, worker or controller")
        return cls(
            id=wire.text("id"),
            address=wire.text("address"),
            role=cast(Literal["worker", "controller"], role),
            raft_role=cast("_RaftRole | None", raft_role),
            constraint=cast(Literal["auto", "worker", "controller"], constraint),
            voter=wire.flag("voter") if "voter" in data else raft_role in ("leader", "follower"),
            ingress=wire.flag("ingress"),
            zone=wire.opt_text("zone"),
            cloud=wire.opt_text("cloud"),
            instance_id=wire.opt_text("instance_id"),
            instance_type=wire.opt_text("instance_type"),
            labels=wire.text_map("labels"),
            architecture=wire.text("architecture"),
            daemon_version=wire.text("daemon_version"),
            state=cast(MachineState, wire.text("state")),
            idle_since=wire.opt_time("idle_since"),
            last_seen=wire.opt_time("last_seen"),
            resources=ClusterResources._from_wire(wire.sub("resources"), path=wire.at("resources")),
            ingress_note=wire.opt_text("ingress_note"),
            sandboxes=wire.opt_text("sandboxes"),
        )


@dataclass(frozen=True)
class VolumeStatus:
    """Placement and health of one volume: one per replica slot of a persistent volume, one for a
    shared volume."""

    id: str
    type: str | None
    app_incarnation: int | str | None
    request_id: str | None
    app_id: str
    name: str
    slot: int | None
    backing: Literal["local", "external"]
    external_id: str | None
    zone: str | None
    machine_id: str | None
    size_bytes: int | None
    state: _VolumeState
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "VolumeStatus")
        return cls(
            id=wire.text("volume_id"),
            type=wire.opt_text("type"),
            app_incarnation=(wire.opt_text("app_incarnation") if isinstance(wire.raw("app_incarnation"), str)
                             else wire.opt_integer("app_incarnation")),
            request_id=wire.opt_text("request_id"),
            app_id=wire.text("app_id"),
            name=wire.text("name"),
            slot=wire.opt_integer("slot"),
            backing=cast(Literal["local", "external"], wire.text("backing")),
            external_id=wire.opt_text("external_id"),
            zone=wire.opt_text("zone"),
            machine_id=wire.opt_text("machine_id"),
            size_bytes=wire.opt_integer("size_bytes"),
            state=cast(_VolumeState, wire.text("state")),
            message=wire.opt_text("message"),
        )


# ── usage and quotas ───────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class UsageRow:
    """The metered usage of a finished job run (``JobRun.usage``): integer core-ms and MiB-ms."""

    day: date | None
    group: dict[str, str | None]
    pod_ms: int
    cpu_reserved_core_ms: int
    cpu_used_core_ms: int
    cpu_burst_core_ms: int
    memory_reserved_mib_ms: int
    memory_used_mib_ms: int
    memory_burst_mib_ms: int
    disk_mib_ms: int
    complete: bool

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UsageRow")
        return cls(
            day=wire.opt_day("day"),
            group=wire.opt_text_map("group"),
            pod_ms=wire.integer("pod_ms"),
            cpu_reserved_core_ms=wire.integer("cpu_reserved_core_ms"),
            cpu_used_core_ms=wire.integer("cpu_used_core_ms"),
            cpu_burst_core_ms=wire.integer("cpu_burst_core_ms"),
            memory_reserved_mib_ms=wire.integer("memory_reserved_mib_ms"),
            memory_used_mib_ms=wire.integer("memory_used_mib_ms"),
            memory_burst_mib_ms=wire.integer("memory_burst_mib_ms"),
            disk_mib_ms=wire.integer("disk_mib_ms"),
            complete=wire.flag("complete"),
        )


@dataclass(frozen=True)
class Held:
    """What a resource or a quota's group holds: placed ``pods``, CPU in cores at the reservation
    and at the maximum, memory in bytes at the reservation and at the maximum, and ``disk`` in
    bytes. Zero for what does not apply. In a quota the reservation of each pod counts with at
    least 0.05 CPU and 64 MiB, in usage as it is. A pod without a maximum counts with all that its
    machine has."""

    pods: int
    reserved_cpu: float
    max_cpu: float
    reserved_memory: int
    max_memory: int
    disk: int

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Held")
        return cls(
            pods=wire.integer("pods"),
            reserved_cpu=wire.number("reserved_cpu"),
            max_cpu=wire.number("max_cpu"),
            reserved_memory=wire.integer("reserved_memory"),
            max_memory=wire.integer("max_memory"),
            disk=wire.integer("disk"),
        )


@dataclass(frozen=True)
class UsageRecord:
    """The usage of one resource under one set of labels from ``start`` to ``end``.

    ``kind`` is ``"app"``, ``"job"``, ``"volume"`` or ``"machine"`` (a kind this SDK does not know
    is kept as sent) and ``resource_id`` the app, job, volume or machine. ``labels`` are the
    workload's labels (empty for a machine) and ``machine_labels`` those of its machines.
    ``usage`` maps quantity names (``"cpu_reserved_core_ms"``, ``"egress_bytes"``...) to the
    integer amount used in the window; only quantities that are not zero appear, and a name this
    SDK does not know is kept. ``held`` is what the resource holds at ``end``. ``id`` is unique
    and the same on every delivery attempt."""

    id: str
    kind: str
    resource_id: str
    labels: Mapping[str, str]
    machine_labels: Mapping[str, str]
    start: datetime
    end: datetime
    usage: Mapping[str, int]
    held: Held

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UsageRecord")
        return cls(
            id=wire.text("id"),
            kind=wire.text("kind"),
            resource_id=wire.text("resource_id"),
            labels=MappingProxyType(wire.text_map("labels")),
            machine_labels=MappingProxyType(wire.text_map("machine_labels")),
            start=wire.time("start"),
            end=wire.time("end"),
            usage=MappingProxyType(wire.integer_map("usage")),
            held=Held._from_wire(wire.sub("held"), path=wire.at("held")),
        )


@dataclass(frozen=True)
class UsageBatch:
    """One delivery of a :class:`~nabedra_container_apps.UsageWebhook`, as
    ``webhook.verify_usage`` returns it. ``id`` is the same on every attempt: deduplicate on it.
    ``split`` is the value of the ``split_by`` label that every record has, or ``None``. A test
    delivery (``cluster.usage.test()``) has no records."""

    id: str
    cluster_id: str
    split: str | None
    records: tuple[UsageRecord, ...]

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UsageBatch")
        at = wire.at("records")
        return cls(
            id=wire.text("id"),
            cluster_id=wire.text("cluster_id"),
            split=wire.opt_text("split"),
            records=tuple(
                UsageRecord._from_wire(item, path=f"{at}[{index}]") for index, item in enumerate(wire.items("records"))
            ),
        )


def _secret_reference(wire: _Wire, name: str) -> Secret:
    """A ``{"secret": "<name>"}`` reference of an answer as a :class:`Secret`."""
    ref = _Wire(wire.sub(name), wire.at(name), wire.what)
    try:
        return Secret(ref.text("secret"))
    except ValidationError:
        raise ref._bad("secret", "must be a secret name (a lowercase DNS label)") from None


@dataclass(frozen=True)
class UsageStatus:
    """The deployed :class:`~nabedra_container_apps.UsageWebhook` and its delivery backlog:
    ``undelivered`` batches are waiting, the oldest sealed at ``oldest_undelivered``;
    ``last_error`` is the last failed attempt's short reason, ``None`` once a later attempt of
    every batch succeeded. ``every`` is a ``Duration`` string. ``version`` is the declaration's
    version."""

    url: str
    secret: Secret
    every: str
    split_by: str | None
    undelivered: int
    oldest_undelivered: datetime | None
    last_error: str | None
    version: int | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UsageStatus")
        every = wire.integer("every")
        if every <= 0:
            raise wire._bad("every", "must be a positive number of milliseconds")
        return cls(
            url=wire.text("url"),
            secret=_secret_reference(wire, "secret"),
            every=format_duration(every),
            split_by=wire.opt_text("split_by"),
            undelivered=wire.integer("undelivered"),
            oldest_undelivered=wire.opt_time("oldest_undelivered"),
            last_error=wire.opt_text("last_error"),
            version=wire.opt_integer("version"),
        )


@dataclass(frozen=True)
class Quota:
    """The limits in force for one label pair (``selector``, value ``"*"`` for the default of its
    key) and what the apps and jobs with that pair hold now. ``cpu`` (in cores) and ``memory`` (in
    bytes) limit ``max_cpu`` and ``max_memory`` of ``held``, ``reserved_cpu`` and ``reserved_memory``
    its fields of the same name; ``None`` is unlimited. ``explicit`` is ``False`` when the pair has
    no quota of its own and the ``*`` quota of the key (or none) applies."""

    selector: Mapping[str, str]
    cpu: float | None
    memory: int | None
    pods: int | None
    explicit: bool
    held: Held
    reserved_cpu: float | None = None
    reserved_memory: int | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Quota")
        cpu_milli = wire.opt_integer("cpu_milli")
        reserved_milli = wire.opt_integer("reserved_cpu_milli")
        return cls(
            selector=MappingProxyType({wire.text("key"): wire.text("value")}),
            cpu=None if cpu_milli is None else cpu_milli / 1000,
            memory=wire.opt_integer("memory_bytes"),
            pods=wire.opt_integer("pods"),
            explicit=wire.flag("explicit"),
            held=Held._from_wire(wire.sub("held"), path=wire.at("held")),
            reserved_cpu=None if reserved_milli is None else reserved_milli / 1000,
            reserved_memory=wire.opt_integer("reserved_memory_bytes"),
        )


# ── jobs, deliveries, secrets, machine scale, tokens ──────────────────────────────────────


def _attempt(data: Any, path: str) -> JSON:
    """One entry of ``JobRun.attempts``, checked as the daemon writes it and returned as the JSON
    the server sent (fields a newer server adds stay in it)."""
    wire = _Wire(data, path, "JobRun")
    wire.integer("attempt")
    wire.text("state")
    wire.opt_text("machine_id")
    wire.opt_text("pod_id")
    wire.time("created_at")
    wire.opt_time("started_at")
    wire.opt_integer("pending_ms")
    wire.opt_time("finished_at")
    wire.opt_text("message")
    wire.opt_integer("exit_code")
    return cast(JSON, data)


@dataclass(frozen=True)
class JobRun:
    """One run of a job. ``attempt`` is the latest attempt (1-based); ``usage`` is set when the
    run finishes."""

    id: str
    job_id: str
    trigger: str
    job_incarnation: int | None
    image: str | None
    event_id: int | None
    scheduled_at: datetime | None
    attempts: tuple[JSON, ...]
    reason: str | None
    revision: int
    attempt: int
    state: RunState
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    message: str | None
    usage: UsageRow | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "JobRun")
        usage = wire.raw("usage")
        return cls(
            id=wire.text("id"),
            job_id=wire.text("job_id"),
            trigger=wire.text("trigger"),
            job_incarnation=wire.opt_integer("job_incarnation"),
            image=wire.opt_text("image"),
            event_id=wire.opt_integer("event_id"),
            scheduled_at=wire.opt_time("scheduled_at"),
            attempts=(
                tuple(_attempt(item, f"{wire.at('attempts')}[{index}]") for index, item in enumerate(wire.items("attempts")))
                if wire.raw("attempts") is not None
                else ()
            ),
            reason=wire.opt_text("reason"),
            revision=wire.integer("revision"),
            attempt=wire.integer("attempt"),
            state=cast(RunState, wire.text("state")),
            created_at=wire.time("created_at"),
            started_at=wire.opt_time("started_at"),
            finished_at=wire.opt_time("finished_at"),
            exit_code=wire.opt_integer("exit_code"),
            message=wire.opt_text("message"),
            usage=None if usage is None else UsageRow._from_wire(usage, path=wire.at("usage")),
        )


@dataclass(frozen=True)
class Delivery:
    """One signed webhook delivery."""

    id: str
    event_id: int
    attempts: int
    state: Literal["pending", "delivered", "failed"]
    last_attempt_at: datetime | None
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Delivery")
        return cls(
            id=wire.text("id"),
            event_id=wire.integer("event_id"),
            attempts=wire.integer("attempts"),
            state=cast(Literal["pending", "delivered", "failed"], wire.text("state")),
            last_attempt_at=wire.opt_time("last_attempt_at"),
            message=wire.opt_text("message"),
        )


@dataclass(frozen=True)
class SecretInfo:
    """Secret metadata; never the value."""

    id: str
    version: int
    updated_at: datetime

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "SecretInfo")
        return cls(id=wire.text("name"), version=wire.integer("version"), updated_at=wire.time("updated_at"))


@dataclass(frozen=True)
class ZoneSpread:
    """Ready copies per zone and the observed spread for one workload."""

    ready: Mapping[str, int] = field(hash=False)
    spread: str

    @classmethod
    def _from_wire(cls, data: Any, *, path: str) -> Self:
        wire = _Wire(data, path, "ZoneSpread")
        return cls(ready=MappingProxyType(wire.integer_map("ready")), spread=wire.text("spread"))


@dataclass(frozen=True)
class MachineScaleStatus:
    """The deployed :class:`~nabedra_container_apps.MachineScale` and the worker count it bounds:
    ``workers`` enrolled workers (controllers are never counted) and ``joining`` workers that
    have not finished joining. ``problem``: why the machines the cluster asked for don't come, in
    the words of the responder (the newest one, such as a limit of the AWS account); ``None`` when
    nothing is wrong. ``version`` is the declaration's version.

    With a zone policy, ``zones`` includes empty zones and ``impaired_zones`` names those
    currently excluded. ``apps[app_id][pod_id]`` gives per-workload coverage. Observed
    ``spread`` alone makes no guarantee about surviving ``capacity``."""

    min: int
    max: int
    workers: int
    joining: int
    version: int | None = None
    problem: str | None = None
    zones: tuple[str, ...] = ()
    impaired_zones: tuple[str, ...] = ()
    capacity: str | None = None
    spread: str | None = None
    apps: Mapping[str, Mapping[str, ZoneSpread]] = field(default_factory=lambda: MappingProxyType({}), hash=False)

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "MachineScaleStatus")
        apps: dict[str, Mapping[str, ZoneSpread]] = {}
        if wire.raw("apps") is not None:
            reports = wire.obj("apps")
            workloads = _Wire(reports, wire.at("apps"), wire.what)
            for app in reports:
                apps[app] = MappingProxyType({
                    pod: ZoneSpread._from_wire(report, path=f"{workloads.at(app)}.{pod}")
                    for pod, report in workloads.obj(app).items()
                })
        return cls(
            min=wire.integer("min"),
            max=wire.integer("max"),
            workers=wire.integer("workers"),
            joining=wire.integer("joining"),
            version=wire.opt_integer("version"),
            problem=wire.opt_text("problem"),
            zones=tuple(wire.texts("zones")) if wire.raw("zones") is not None else (),
            impaired_zones=tuple(wire.texts("impaired_zones")) if wire.raw("impaired_zones") is not None else (),
            capacity=wire.opt_text("capacity"),
            spread=wire.opt_text("spread"),
            apps=MappingProxyType(apps),
        )


@dataclass(frozen=True)
class UpdateCheck:
    """One check of the release source. ``result`` is ``"update"`` (a newer release is being
    installed), ``"up_to_date"``, ``"refused"`` (the source offers something this cluster must not
    install) or ``"unreachable"``; ``message`` says it in words. ``version`` is the one offered,
    ``None`` when it could not be read."""

    at: datetime
    result: str
    version: str | None
    message: str

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UpdateCheck")
        return cls(
            at=wire.time("at"),
            result=wire.text("result"),
            version=wire.opt_text("version"),
            message=wire.text("message"),
        )


@dataclass(frozen=True)
class MachineUpdate:
    """One machine in an :class:`UpdateStatus`. ``state`` is ``"waiting"``, ``"updating"``,
    ``"updated"`` or ``"failed"``; ``reason`` says why it failed, or why it still waits."""

    machine_id: str
    role: str
    version: str
    state: str
    reason: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "MachineUpdate")
        return cls(
            machine_id=wire.text("machine_id"),
            role=wire.text("role"),
            version=wire.text("version"),
            state=wire.text("state"),
            reason=wire.opt_text("reason"),
        )


@dataclass(frozen=True)
class UpdateStatus:
    """The updates of ``nca`` (``cluster.updates``). ``version`` is what the cluster runs (the lowest
    while machines differ) and ``target`` what it is moving to. ``state`` is ``"idle"``,
    ``"updating"`` or ``"stopped"`` (a machine could not be updated: ``reason`` names it).
    ``reason`` also names a controller that an open update waits for, and what to do.
    ``automatic`` and ``source`` are in force; ``next_check`` is ``None`` when ``automatic`` is
    false."""

    version: str
    target: str | None
    state: str
    reason: str | None
    automatic: bool
    source: str
    last_check: UpdateCheck | None
    next_check: datetime | None
    machines: tuple[MachineUpdate, ...]

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "UpdateStatus")
        last = wire.raw("last_check")
        machines = wire.sub("machines")
        if not isinstance(machines, list):
            raise wire._bad("machines", "must be a list")
        return cls(
            version=wire.text("version"),
            target=wire.opt_text("target"),
            state=wire.text("state"),
            reason=wire.opt_text("reason"),
            automatic=wire.flag("automatic"),
            source=wire.text("source"),
            last_check=None if last is None else UpdateCheck._from_wire(last, path=wire.at("last_check")),
            next_check=wire.opt_time("next_check"),
            machines=tuple(
                MachineUpdate._from_wire(m, path=f"{wire.at('machines')}[{i}]") for i, m in enumerate(machines)
            ),
        )


@dataclass(frozen=True)
class Link:
    """One website this cluster is linked to (``cluster.links``). ``name`` is the website's name
    for this cluster. ``scope`` is what the website may do; ``workloads`` are those a ``deploy``
    link can still deploy, else empty. ``state`` is ``"connecting"`` (the website has not accepted
    the link's key yet), ``"connected"`` or ``"failing"`` (the last call failed: ``reason`` says
    why). ``last_answer_at`` is when the website last answered."""

    id: str
    url: str
    name: str | None
    scope: TokenScope
    workloads: tuple[str, ...]
    state: Literal["connecting", "connected", "failing"]
    reason: str | None
    last_answer_at: datetime | None
    created_at: datetime

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Link")
        return cls(
            id=wire.text("id"),
            url=wire.text("url"),
            name=wire.opt_text("name"),
            scope=cast(TokenScope, wire.text("scope")),
            workloads=tuple(wire.texts("workloads")) if wire.raw("workloads") is not None else (),
            state=cast(Literal["connecting", "connected", "failing"], wire.text("state")),
            reason=wire.opt_text("reason"),
            last_answer_at=wire.opt_time("last_answer_at"),
            created_at=wire.time("created_at"),
        )


@dataclass(frozen=True)
class Certificate:
    """A certificate's metadata; never the private key. ``id`` is the first 12 hex
    characters of the SHA-256 of the leaf certificate. ``domains`` are the DNS names it covers,
    sorted (``"*.example.com"`` for a wildcard). ``routes`` are the route IDs served with it now.

    ``kind`` is ``"uploaded"`` (added with ``add``), ``"automatic"`` (the cluster gets and renews
    it) or ``"internal"`` (the cluster signs it itself). ``state`` is ``"ready"``, ``"expired"``,
    or for one that is not uploaded also ``"waiting"``, ``"issuing"`` or ``"failing"``; then
    ``reason`` says what is wrong and what to do, and ``next_try`` when it is tried again. A
    domain that has no certificate yet has no ``id``, issuer, key type or dates.

    ``root`` is set only by ``get`` of an internal certificate: what clients have to trust (PEM)."""

    id: str | None
    domains: tuple[str, ...]
    issuer: str | None
    key_type: str | None
    not_before: datetime | None
    expires_at: datetime | None
    created_at: datetime | None
    routes: tuple[str, ...]
    kind: str
    state: str
    reason: str | None = None
    renews_at: datetime | None = None
    next_try: datetime | None = None
    root: str | None = None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Certificate")
        return cls(
            id=wire.text("id"),
            domains=tuple(wire.texts("domains")),
            issuer=wire.text("issuer"),
            key_type=wire.text("key_type"),
            not_before=wire.time("not_before"),
            expires_at=wire.time("expires_at"),
            created_at=wire.time("created_at"),
            routes=tuple(wire.texts("routes")) if wire.raw("routes") is not None else (),
            kind=wire.text("kind"),
            state=wire.text("state"),
            reason=wire.opt_text("reason"),
            renews_at=wire.opt_time("renews_at"),
            next_try=wire.opt_time("next_try"),
            root=wire.opt_text("root"),
        )

    @classmethod
    def _pending_from_wire(cls, data: Any, *, path: str = "") -> Self:
        """A domain without a certificate (``pending`` of the list)."""
        wire = _Wire(data, path, "Certificate")
        return cls(
            id=None,
            domains=tuple(wire.texts("domains")),
            issuer=None,
            key_type=None,
            not_before=None,
            expires_at=None,
            created_at=None,
            routes=tuple(wire.texts("routes")) if wire.raw("routes") is not None else (),
            kind=wire.text("kind"),
            state=wire.text("state"),
            reason=wire.opt_text("reason"),
            next_try=wire.opt_time("next_try"),
        )


@dataclass(frozen=True)
class Token:
    """An issued credential, or its metadata. ``value`` (and ``bootstrap`` for join scopes, a
    shell script that installs ``nca`` and joins) are set only in the issuance answer; ``repr``
    never shows them."""

    id: str
    scope: TokenScope
    value: str | None
    bootstrap: str | None
    expires_at: datetime | None
    uses_left: int | None
    workloads: tuple[str, ...]
    labels: dict[str, str] = field(default_factory=dict, hash=False)
    secrets: tuple[str, ...] = ()
    connects_to: tuple[str, ...] = ()

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Token")
        grant = _Wire(wire.raw("sandbox"), wire.at("sandbox"), "Token") if wire.raw("sandbox") is not None else None
        return cls(
            id=wire.text("id"),
            scope=cast(TokenScope, wire.text("scope")),
            value=wire.opt_text("value"),
            bootstrap=wire.opt_text("bootstrap"),
            expires_at=wire.opt_time("expires_at"),
            uses_left=wire.opt_integer("uses_left"),
            workloads=tuple(wire.texts("workloads")) if wire.raw("workloads") is not None else (),
            labels=grant.text_map("labels") if grant else {},
            secrets=tuple(grant.texts("secrets")) if grant else (),
            connects_to=tuple(grant.texts("connects_to")) if grant else (),
        )

    def __repr__(self) -> str:
        value = None if self.value is None else "***"
        bootstrap = None if self.bootstrap is None else "***"
        return (
            f"Token(id={self.id!r}, scope={self.scope!r}, value={value!r}, bootstrap={bootstrap!r}, "
            f"expires_at={self.expires_at!r}, uses_left={self.uses_left!r})"
        )


# ── deployments and history ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Revision:
    """One committed change of a resource: ``id`` is the cluster revision of the commit, ``spec``
    the declaration's wire JSON (secret references only) and ``resolved_images`` the pinned image
    references a rollback restores."""

    id: int
    kind: str
    resource_id: str
    created_at: datetime
    spec: JSON = field(repr=False)
    resolved_images: dict[str, str]

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Revision")
        return cls(
            id=wire.integer("id"),
            kind=wire.text("kind"),
            resource_id=wire.text("resource_id"),
            created_at=wire.time("created_at"),
            spec=wire.obj("spec"),
            resolved_images=wire.text_map("resolved_images"),
        )


@dataclass(frozen=True)
class Change:
    """One changed resource of a deployment. ``diff`` maps changed field paths to
    ``{"before", "after"}`` with plain env values hashed and secrets as references."""

    action: Literal["create", "update", "remove"]
    kind: str
    resource_id: str
    diff: JSON = field(repr=False)
    requires_rollout: bool

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Change")
        return cls(
            action=cast(Literal["create", "update", "remove"], wire.text("action")),
            kind=wire.text("kind"),
            resource_id=wire.text("resource_id"),
            diff=wire.obj("diff"),
            requires_rollout=wire.flag("requires_rollout"),
        )


@dataclass(frozen=True)
class DeploymentStatus:
    """Rollout progress of one deployment's target generation."""

    id: str
    revision: int
    state: DeploymentState
    apps: list[AppStatus]
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "DeploymentStatus")
        apps_path = wire.at("apps")
        return cls(
            id=wire.text("deployment_id"),
            revision=wire.integer("revision"),
            state=cast(DeploymentState, wire.text("state")),
            apps=[
                AppStatus._from_wire(item, path=f"{apps_path}[{index}]")
                for index, item in enumerate(wire.items("apps"))
            ],
            message=wire.opt_text("message"),
        )
