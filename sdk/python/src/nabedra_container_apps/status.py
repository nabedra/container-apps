"""Read-only results the cluster returns (plan: "Shared result types" of ``cluster.md`` and the
"Result types" of each module; wire: ``docs/api/v2.md`` §9 and §10).

Every class is a frozen snapshot: no field reads the network. Timestamps are timezone-aware UTC
``datetime`` (integer Unix milliseconds on the wire), dates are ``datetime.date`` and money is
``decimal.Decimal`` read from the wire's decimal strings, never through ``float``.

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
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Self, cast

from ._units import JSON, datetime_from_ms
from .errors import ContainerAppsError, ValidationError, _malformed_answer

__all__ = [
    "PodState",
    "MachineState",
    "RunState",
    "DeploymentAction",
    "DeploymentState",
    "TokenScope",
    "Quantity",
    "ClusterResources",
    "ClusterStatus",
    "Metrics",
    "Log",
    "CheckResult",
    "AppStatus",
    "Pod",
    "Machine",
    "VolumeStatus",
    "CronRun",
    "Delivery",
    "SecretInfo",
    "RegistryInfo",
    "Token",
    "UsageRow",
    "CostRow",
    "Revision",
    "Change",
    "DeploymentStatus",
]

PodState = Literal["pending", "pulling", "starting", "running", "ready", "draining", "stopped", "failed", "unknown"]
MachineState = Literal["joining", "active", "suspect", "unreachable", "draining", "left"]
RunState = Literal["pending", "running", "succeeded", "failed", "cancelled"]
DeploymentAction = Literal["created", "updated", "unchanged", "restarted"]
DeploymentState = Literal["pending", "rolling_out", "ready", "failed", "superseded", "stopped"]
TokenScope = Literal["admin", "read", "infrastructure", "join-as-worker", "join-as-controller"]

# ``AppStatus.state`` (v2.md §9, §10.2): the deployment states of the app's current generation
# (never ``superseded``) plus ``degraded`` (decision 47). A deployment's own state is a
# ``DeploymentState`` and is never ``degraded``.
_AppState = Literal["pending", "rolling_out", "ready", "failed", "stopped", "degraded"]
_RaftRole = Literal["leader", "follower", "learner"]
# Decision 38: ``machines.pods`` lists a cron run attempt with ``kind: "cron"``.
_PodKind = Literal["app", "handler", "cron"]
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

    def money(self, name: str) -> Decimal:
        value = self._need(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return Decimal(value)
        if not isinstance(value, str):
            raise self._bad(name, "must be a decimal string")
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise self._bad(name, "must be a decimal string") from None
        if not amount.is_finite():
            raise self._bad(name, "must be a finite decimal")
        return amount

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

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "ClusterResources")
        return cls(
            capacity=Quantity._from_wire(wire.sub("capacity"), path=wire.at("capacity")),
            allocatable=Quantity._from_wire(wire.sub("allocatable"), path=wire.at("allocatable")),
            allocated=Quantity._from_wire(wire.sub("allocated"), path=wire.at("allocated")),
            available=Quantity._from_wire(wire.sub("available"), path=wire.at("available")),
        )


@dataclass(frozen=True)
class ClusterStatus:
    """Logical cluster health. ``revision`` goes up on every deploy and remove; pass it as
    ``expected_revision`` to make a deploy fail instead of overwriting a change made since."""

    id: str
    name: str
    revision: int
    leader_id: str | None
    voter_ids: list[str]
    quorum_available: bool
    machine_count: int
    app_count: int
    pod_count: int

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "ClusterStatus")
        return cls(
            id=wire.text("id"),
            name=wire.text("name"),
            revision=wire.integer("revision"),
            leader_id=wire.opt_text("leader_id"),
            voter_ids=wire.texts("voter_ids"),
            quorum_available=wire.flag("quorum_available"),
            machine_count=wire.integer("machine_count"),
            app_count=wire.integer("app_count"),
            pod_count=wire.integer("pod_count"),
        )


@dataclass(frozen=True)
class Metrics:
    """Observed usage at a point in time: CPU in cores, memory in bytes, named custom metrics."""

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

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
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
    """

    app_id: str
    revision: int
    generation: int
    desired_pods: int
    ready_pods: int
    running_pods: int
    pending_pods: int
    stopped: bool
    state: _AppState
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "AppStatus")
        return cls(
            app_id=wire.text("app_id"),
            revision=wire.integer("revision"),
            generation=wire.integer("generation"),
            desired_pods=wire.integer("desired_pods"),
            ready_pods=wire.integer("ready_pods"),
            running_pods=wire.integer("running_pods"),
            pending_pods=wire.integer("pending_pods"),
            stopped=wire.flag("stopped"),
            state=cast(_AppState, wire.text("state")),
            message=wire.opt_text("message"),
        )


@dataclass(frozen=True)
class Pod:
    """One replica of an app's ``PodSpec`` (``kind="app"``), one handler run
    (``kind="handler"``) or one cron run attempt (``kind="cron"``, listed by
    ``machines.pods``); a kind this SDK does not know is kept as sent. ``image`` is the
    digest-pinned reference. A pod the app should run that has no machine yet has
    ``machine_id=None`` and ``status="pending"``, with the reason in ``message``."""

    id: str
    app_id: str
    kind: _PodKind
    machine_id: str | None
    generation: int
    image: str
    status: PodState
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
            app_id=wire.text("app_id"),
            kind=cast(_PodKind, wire.text("kind")),
            machine_id=wire.opt_text("machine_id"),
            generation=wire.integer("generation"),
            image=wire.text("image"),
            status=cast(PodState, wire.text("status")),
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
    status: MachineState
    idle_since: datetime | None
    last_seen: datetime | None
    resources: ClusterResources

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Machine")
        return cls(
            id=wire.text("id"),
            address=wire.text("address"),
            role=cast(Literal["worker", "controller"], wire.text("role")),
            raft_role=cast("_RaftRole | None", wire.opt_text("raft_role")),
            ingress=wire.flag("ingress"),
            zone=wire.opt_text("zone"),
            cloud=wire.opt_text("cloud"),
            instance_id=wire.opt_text("instance_id"),
            instance_type=wire.opt_text("instance_type"),
            labels=wire.text_map("labels"),
            architecture=wire.text("architecture"),
            daemon_version=wire.text("daemon_version"),
            status=cast(MachineState, wire.text("status")),
            idle_since=wire.opt_time("idle_since"),
            last_seen=wire.opt_time("last_seen"),
            resources=ClusterResources._from_wire(wire.sub("resources"), path=wire.at("resources")),
        )


@dataclass(frozen=True)
class VolumeStatus:
    """Placement and health of one volume: one per replica slot of a persistent volume, one for a
    shared volume."""

    volume_id: str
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
            volume_id=wire.text("volume_id"),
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


# ── usage and costs ────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class UsageRow:
    """Metered usage of one group (and day with ``daily=True``): integer core-ms and MiB-ms.
    ``complete`` is ``False`` while the range includes today."""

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
class CostRow:
    """Computed cost of one group (and day): exact decimals rounded once to the currency's minor
    unit."""

    day: date | None
    group: dict[str, str | None]
    currency: str
    cpu: Decimal
    memory: Decimal
    disk: Decimal
    total: Decimal
    complete: bool

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "CostRow")
        return cls(
            day=wire.opt_day("day"),
            group=wire.opt_text_map("group"),
            currency=wire.text("currency"),
            cpu=wire.money("cpu"),
            memory=wire.money("memory"),
            disk=wire.money("disk"),
            total=wire.money("total"),
            complete=wire.flag("complete"),
        )


# ── crons, deliveries, secrets, registries, tokens ─────────────────────────────────────────


@dataclass(frozen=True)
class CronRun:
    """One run of a cron. ``attempt`` is the latest attempt (1-based); ``usage`` is set when the
    run finishes."""

    id: str
    cron_id: str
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
        wire = _Wire(data, path, "CronRun")
        usage = wire.raw("usage")
        return cls(
            id=wire.text("id"),
            cron_id=wire.text("cron_id"),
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
    """One webhook delivery or handler run of an event. ``pod_id`` is the pod of a handler run's
    last attempt."""

    id: str
    event_id: int
    attempts: int
    state: Literal["pending", "delivered", "failed"]
    last_attempt_at: datetime | None
    pod_id: str | None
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
            pod_id=wire.opt_text("pod_id"),
            message=wire.opt_text("message"),
        )


@dataclass(frozen=True)
class SecretInfo:
    """Secret metadata; never the value."""

    name: str
    version: int
    updated_at: datetime

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "SecretInfo")
        return cls(name=wire.text("name"), version=wire.integer("version"), updated_at=wire.time("updated_at"))


@dataclass(frozen=True)
class RegistryInfo:
    """A registry login's metadata; never the password."""

    host: str
    username: str
    updated_at: datetime

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "RegistryInfo")
        return cls(host=wire.text("host"), username=wire.text("username"), updated_at=wire.time("updated_at"))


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

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "Token")
        return cls(
            id=wire.text("id"),
            scope=cast(TokenScope, wire.text("scope")),
            value=wire.opt_text("value"),
            bootstrap=wire.opt_text("bootstrap"),
            expires_at=wire.opt_time("expires_at"),
            uses_left=wire.opt_integer("uses_left"),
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
    spec: JSON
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
    diff: JSON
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

    deployment_id: str
    revision: int
    state: DeploymentState
    apps: list[AppStatus]
    message: str | None

    @classmethod
    def _from_wire(cls, data: Any, *, path: str = "") -> Self:
        wire = _Wire(data, path, "DeploymentStatus")
        apps_path = wire.at("apps")
        return cls(
            deployment_id=wire.text("deployment_id"),
            revision=wire.integer("revision"),
            state=cast(DeploymentState, wire.text("state")),
            apps=[
                AppStatus._from_wire(item, path=f"{apps_path}[{index}]")
                for index, item in enumerate(wire.items("apps"))
            ],
            message=wire.opt_text("message"),
        )
