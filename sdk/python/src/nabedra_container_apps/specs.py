"""Specs: plain typed dataclasses, local and serialisable. Plan: SDK reference, Contracts.

``to_dict()`` produces the blueprint JSON exactly as the daemon's ``types.rs`` serialises it
(field for field, defaults included), and ``from_dict()`` reads it back, so
``Blueprint.from_dict(bp.to_dict()) == bp``. Durations and sizes are strings (``"10s"``,
``"8Gi"``), CPU is cores as a number.
"""

from __future__ import annotations

import calendar
import contextvars
import datetime
import functools
import json
import math
from dataclasses import dataclass, field
from functools import wraps
from inspect import signature
from typing import Any, Callable, Dict, Iterable, List, Optional, ParamSpec, Set, Tuple, TypeVar, Union

from .credentials import Credentials, Secret
from .errors import ValidationError
from .units import is_valid_name, parse_duration, parse_size

__all__ = [
    "Blueprint",
    "Cell",
    "App",
    "Pod",
    "Placement",
    "MachineSelector",
    "Resources",
    "Capacity",
    "HealthCheck",
    "Lifecycle",
    "Volume",
    "StorageDriver",
    "Mount",
    "Connection",
    "Route",
    "Job",
    "Cron",
    "Registry",
    "Image",
    "Webhook",
    "Autoscaling",
    "Metric",
    "MachineAutoscaling",
    "Role",
]

T = TypeVar("T")
P = ParamSpec("P")
Command = Union[str, List[str], None]


# Set while ``Blueprint.from_dict`` decodes: value checks of the specs wait for ``validate()``,
# which reports every problem with its field path.
_LENIENT: contextvars.ContextVar[bool] = contextvars.ContextVar("nca_lenient_decode", default=False)


def _validate_decoded_spec(read: Callable[P, T]) -> Callable[P, T]:
    @wraps(read)
    def decode(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return read(*args, **kwargs)
        except TypeError:
            # Keep Python's ordinary error for an invalid invocation signature.
            signature(read).bind(*args, **kwargs)
        except (AttributeError, KeyError, ValueError, OverflowError):
            pass
        raise ValidationError(f"invalid data for {read.__qualname__}") from None

    return decode


def _list(v: Any, f: Callable[[Any], T]) -> List[T]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValidationError(f"expected a list, got {v!r}")
    return [f(x) for x in v]


def _opt(v: Any, f: Callable[[Any], T]) -> Optional[T]:
    return None if v is None else f(v)


def _strmap(v: Any) -> Dict[str, str]:
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise ValidationError(f"expected a map, got {v!r}")
    return {str(k): str(x) for k, x in v.items()}


def _argv(cmd: Command) -> Optional[List[str]]:
    """A command as an argv list; a string runs through ``/bin/sh -c``."""
    if cmd is None:
        return None
    if isinstance(cmd, str):
        return ["/bin/sh", "-c", cmd]
    return [str(c) for c in cmd]


def _cpu(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or (
        isinstance(v, float) and not math.isfinite(v)
    ):
        raise ValidationError(f"cpu must be a finite non-negative number of cores, got {v!r}")
    return v


def _check_unit(value: Any, parse: Callable[[Any], object], field_name: str, *, optional: bool) -> None:
    if value is None and optional:
        return
    try:
        parse(value)
    except ValidationError:
        raise ValidationError(f"invalid {field_name} unit") from None


def _name_of(v: Any) -> str:
    return v if isinstance(v, str) else str(getattr(v, "name", v))


# ── placement and resources ─────────────────────────────────────────────────────────────


@dataclass
class MachineSelector:
    labels: Dict[str, str] = field(default_factory=dict)
    architecture: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"labels": dict(self.labels), "architecture": self.architecture}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "MachineSelector":
        return cls(labels=_strmap(d.get("labels")), architecture=d.get("architecture"))


@dataclass
class Placement:
    isolation: str = "shared"  # "shared" | "app" | "pod"
    strategy: str = "pack"  # "pack" | "spread"
    distinct_machines: bool = False
    cells: Optional[List[str]] = None
    selector: Optional[MachineSelector] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "isolation": self.isolation,
            "strategy": self.strategy,
            "distinct_machines": bool(self.distinct_machines),
            "cells": None if self.cells is None else [_name_of(c) for c in self.cells],
            "selector": None if self.selector is None else self.selector.to_dict(),
        }

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Placement":
        return cls(
            isolation=d.get("isolation", "shared"),
            strategy=d.get("strategy", "pack"),
            distinct_machines=bool(d.get("distinct_machines", False)),
            cells=_opt(d.get("cells"), lambda v: _list(v, str)),
            selector=_opt(d.get("selector"), MachineSelector.from_dict),
        )


@dataclass
class Capacity:
    cpu: Optional[float] = None
    memory: Optional[str] = None
    gpu: int = 0
    disk: Optional[str] = None

    def __post_init__(self) -> None:
        if _LENIENT.get():
            return
        _cpu(self.cpu)
        _check_unit(self.memory, parse_size, "memory", optional=True)
        _check_unit(self.disk, parse_size, "disk", optional=True)

    def to_dict(self) -> Dict[str, Any]:
        return {"cpu": _cpu(self.cpu), "memory": self.memory, "gpu": int(self.gpu), "disk": self.disk}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Capacity":
        return cls(cpu=d.get("cpu"), memory=d.get("memory"), gpu=int(d.get("gpu") or 0), disk=d.get("disk"))


@dataclass
class Resources:
    """The simple form (``cpu``, ``memory``, ``gpu``, ``disk``) sets both requests and limits."""

    cpu: Optional[float] = None
    memory: Optional[str] = None
    gpu: int = 0
    disk: Optional[str] = None
    requests: Optional[Capacity] = None
    limits: Optional[Capacity] = None

    def __post_init__(self) -> None:
        if _LENIENT.get():
            return
        _cpu(self.cpu)
        _check_unit(self.memory, parse_size, "memory", optional=True)
        _check_unit(self.disk, parse_size, "disk", optional=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cpu": _cpu(self.cpu),
            "memory": self.memory,
            "gpu": int(self.gpu),
            "disk": self.disk,
            "requests": None if self.requests is None else self.requests.to_dict(),
            "limits": None if self.limits is None else self.limits.to_dict(),
        }

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Resources":
        return cls(
            cpu=d.get("cpu"),
            memory=d.get("memory"),
            gpu=int(d.get("gpu") or 0),
            disk=d.get("disk"),
            requests=_opt(d.get("requests"), Capacity.from_dict),
            limits=_opt(d.get("limits"), Capacity.from_dict),
        )


# ── health and lifecycle ────────────────────────────────────────────────────────────────


@dataclass
class HealthCheck:
    """Build with :meth:`http`, :meth:`tcp` or :meth:`exec`."""

    type: str
    path: Optional[str] = None
    port: Optional[int] = None
    command: Optional[List[str]] = None
    interval: str = "10s"
    timeout: str = "2s"
    retries: int = 3

    def __post_init__(self) -> None:
        if _LENIENT.get():
            return
        _check_unit(self.interval, parse_duration, "health interval", optional=False)
        _check_unit(self.timeout, parse_duration, "health timeout", optional=False)

    @classmethod
    def http(cls, path: str, port: Optional[int] = None, interval: str = "10s", timeout: str = "2s",
             retries: int = 3) -> "HealthCheck":
        return cls("http", path=path, port=port, interval=interval, timeout=timeout, retries=retries)

    @classmethod
    def tcp(cls, port: int, interval: str = "10s", timeout: str = "2s", retries: int = 3) -> "HealthCheck":
        return cls("tcp", port=port, interval=interval, timeout=timeout, retries=retries)

    @classmethod
    def exec(cls, command: Union[str, List[str]], interval: str = "10s", timeout: str = "2s",
             retries: int = 3) -> "HealthCheck":
        return cls("exec", command=_argv(command), interval=interval, timeout=timeout, retries=retries)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"type": self.type}
        if self.type == "http":
            d["path"] = self.path
            d["port"] = self.port
        elif self.type == "tcp":
            d["port"] = self.port
        elif self.type == "exec":
            d["command"] = list(self.command or [])
        d.update(interval=self.interval, timeout=self.timeout, retries=int(self.retries))
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "HealthCheck":
        return cls(
            type=str(d.get("type", "")),
            path=d.get("path"),
            port=d.get("port"),
            command=_opt(d.get("command"), lambda v: _list(v, str)),
            interval=d.get("interval", "10s"),
            timeout=d.get("timeout", "2s"),
            retries=int(d.get("retries", 3)),
        )


@dataclass(eq=False)
class Lifecycle:
    """Hooks are commands run inside the container (a string runs through ``/bin/sh -c``)."""

    on_start: Command = None
    on_drain: Command = None
    on_stop: Command = None
    grace_period: str = "60s"
    drain_timeout: str = "10m"

    def __post_init__(self) -> None:
        if _LENIENT.get():
            return
        _check_unit(self.grace_period, parse_duration, "grace_period", optional=False)
        _check_unit(self.drain_timeout, parse_duration, "drain_timeout", optional=False)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Lifecycle) and self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "on_start": _argv(self.on_start),
            "on_drain": _argv(self.on_drain),
            "on_stop": _argv(self.on_stop),
            "grace_period": self.grace_period,
            "drain_timeout": self.drain_timeout,
        }

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Lifecycle":
        f = lambda v: _list(v, str)  # noqa: E731
        return cls(
            on_start=_opt(d.get("on_start"), f),
            on_drain=_opt(d.get("on_drain"), f),
            on_stop=_opt(d.get("on_stop"), f),
            grace_period=d.get("grace_period", "60s"),
            drain_timeout=d.get("drain_timeout", "10m"),
        )


# ── scaling ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Metric:
    """Build with :meth:`cpu`, :meth:`memory` or :meth:`custom` (fed by ``pod.metrics_push``)."""

    type: str
    target: float
    name: Optional[str] = None

    @classmethod
    def cpu(cls, target: float) -> "Metric":
        return cls("cpu", float(target))

    @classmethod
    def memory(cls, target: float) -> "Metric":
        return cls("memory", float(target))

    @classmethod
    def custom(cls, name: str, target: float) -> "Metric":
        return cls("custom", float(target), name=name)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"type": self.type}
        if self.type == "custom":
            d["name"] = self.name
        d["target"] = float(self.target)
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Metric":
        return cls(type=str(d.get("type", "")), target=float(d.get("target", 0.0)), name=d.get("name"))


@dataclass
class Autoscaling:
    """Pod autoscaling policy (should-ship)."""

    min_replicas: int = 1
    max_replicas: int = 1
    metrics: List[Metric] = field(default_factory=list)
    cooldown: str = "60s"
    idle_timeout: Optional[str] = None
    paused: bool = False  # server-side, set by cluster.autoscaling.pause

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "min_replicas": int(self.min_replicas),
            "max_replicas": int(self.max_replicas),
            "metrics": [m.to_dict() for m in self.metrics],
            "cooldown": self.cooldown,
            "idle_timeout": self.idle_timeout,
        }
        if self.paused:
            d["paused"] = True
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Autoscaling":
        return cls(
            min_replicas=int(d.get("min_replicas", 1)),
            max_replicas=int(d.get("max_replicas", 1)),
            metrics=_list(d.get("metrics"), Metric.from_dict),
            cooldown=d.get("cooldown", "60s"),
            idle_timeout=d.get("idle_timeout"),
            paused=bool(d.get("paused", False)),
        )


# ── storage ─────────────────────────────────────────────────────────────────────────────


@dataclass(init=False, repr=False, eq=False)
class StorageDriver:
    """``StorageDriver("local")`` or ``StorageDriver("hostpath", path="/mnt/share")``."""

    name: str
    config: Dict[str, str]

    def __init__(self, name: str = "local", **config: Any) -> None:
        self.name = name
        self.config = {str(k): str(v) for k, v in config.items()}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, StorageDriver) and (self.name, self.config) == (other.name, other.config)

    def __repr__(self) -> str:
        extra = "".join(f", {k}={v!r}" for k, v in sorted(self.config.items()))
        return f"StorageDriver({self.name!r}{extra})"

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"name": self.name}
        d.update(sorted(self.config.items()))
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "StorageDriver":
        rest = {k: v for k, v in d.items() if k != "name"}
        return cls(str(d.get("name", "local")), **rest)


@dataclass
class Volume:
    name: str
    type: str = "ephemeral"  # "ephemeral" | "memory" | "persistent" | "shared"
    scope: str = "pod"  # "pod" | "machine" | "app" | "cluster"
    size: Optional[str] = None
    driver: StorageDriver = field(default_factory=StorageDriver)
    retain: bool = True
    app: Optional[str] = None  # set on top-level blueprint volumes only

    def __post_init__(self) -> None:
        if _LENIENT.get():
            return
        _check_unit(self.size, parse_size, "volume size", optional=True)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"name": self.name}
        if self.app is not None:
            d["app"] = self.app
        d.update(type=self.type, scope=self.scope, size=self.size, driver=self.driver.to_dict(),
                 retain=bool(self.retain))
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Volume":
        return cls(
            name=str(d.get("name", "")),
            type=d.get("type", "ephemeral"),
            scope=d.get("scope", "pod"),
            size=d.get("size"),
            driver=StorageDriver.from_dict(d["driver"]) if isinstance(d.get("driver"), dict) else StorageDriver(),
            retain=bool(d.get("retain", True)),
            app=d.get("app"),
        )


@dataclass
class Mount:
    volume: Union[str, Volume]
    path: str
    read_only: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"volume": _name_of(self.volume), "path": self.path, "read_only": bool(self.read_only)}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Mount":
        return cls(volume=str(d.get("volume", "")), path=str(d.get("path", "")),
                   read_only=bool(d.get("read_only", False)))


# ── images and registries ───────────────────────────────────────────────────────────────


class Image:
    """``Image("nginx:stable")`` or ``Image(registry=..., repository=..., tag=None, digest=None)``."""

    def __init__(self, ref: Optional[str] = None, *, registry: Optional[str] = None,
                 repository: Optional[str] = None, tag: Optional[str] = None,
                 digest: Optional[str] = None) -> None:
        if ref is not None:
            registry, repository, tag, digest = _split_image(ref)
        if not repository:
            raise ValidationError("an image needs a repository")
        self.registry = registry
        self.repository = repository
        self.tag = tag
        self.digest = digest

    def with_tag(self, tag: str) -> "Image":
        return Image(registry=self.registry, repository=self.repository, tag=tag, digest=None)

    def with_digest(self, digest: str) -> "Image":
        return Image(registry=self.registry, repository=self.repository, tag=self.tag, digest=digest)

    @property
    def ref(self) -> str:
        s = f"{self.registry}/{self.repository}" if self.registry else self.repository
        if self.tag:
            s += f":{self.tag}"
        if self.digest:
            s += f"@{self.digest}"
        return s

    def __str__(self) -> str:
        return self.ref

    def __repr__(self) -> str:
        return f"Image({self.ref!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Image) and self.ref == other.ref

    def __hash__(self) -> int:
        return hash(self.ref)


def _split_image(ref: str) -> Tuple[Optional[str], str, Optional[str], Optional[str]]:
    if not isinstance(ref, str) or not ref.strip():
        raise ValidationError(f"bad image reference {ref!r}")
    rest, at, digest_text = ref.partition("@")
    digest = digest_text if at else None
    registry: Optional[str] = None
    first, sep, remainder = rest.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        registry, rest = first, remainder
    tag: Optional[str] = None
    last_slash = rest.rfind("/")
    colon = rest.rfind(":")
    if colon > last_slash:
        rest, tag = rest[:colon], rest[colon + 1:]
    return registry, rest, tag, digest


@dataclass
class Registry:
    name: str
    url: str
    auth: Optional[Credentials] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "url": self.url, "auth": None if self.auth is None else self.auth.to_dict()}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Registry":
        return cls(name=str(d.get("name", "")), url=str(d.get("url", "")),
                   auth=_opt(d.get("auth"), Credentials.from_dict))


# ── network ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Connection:
    """``source`` and ``target`` are ``"app"`` or ``"app/pod"``; its id is ``"source->target"``."""

    source: str
    target: str
    ports: List[int] = field(default_factory=list)
    protocol: str = "tcp"  # "tcp" | "udp"
    bidirectional: bool = False
    name: Optional[str] = None

    @property
    def id(self) -> str:
        return self.name or f"{self.source}->{self.target}"

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {}
        if self.name is not None:
            d["name"] = self.name
        d.update(source=self.source, target=self.target, ports=[int(p) for p in self.ports],
                 protocol=self.protocol, bidirectional=bool(self.bidirectional))
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Connection":
        return cls(source=str(d.get("source", "")), target=str(d.get("target", "")),
                   ports=_list(d.get("ports"), int), protocol=d.get("protocol", "tcp"),
                   bidirectional=bool(d.get("bidirectional", False)), name=d.get("name"))


@dataclass
class Route:
    """``target`` is ``"pod:port"`` in the route's app; ``https`` is ``True``, ``False`` or ``"internal"``."""

    name: str
    domain: str
    target: str
    https: Union[bool, str] = True
    path: str = "/"
    app: Optional[str] = None  # set on top-level blueprint routes only

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"name": self.name}
        if self.app is not None:
            d["app"] = self.app
        d.update(domain=self.domain, target=self.target, https=self.https, path=self.path)
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Route":
        return cls(name=str(d.get("name", "")), domain=str(d.get("domain", "")),
                   target=str(d.get("target", "")), https=d.get("https", True), path=d.get("path", "/"),
                   app=d.get("app"))


# ── jobs ────────────────────────────────────────────────────────────────────────────────


@dataclass
class Job:
    name: str
    image: Union[str, Image]
    command: List[str] = field(default_factory=list)
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    resources: Optional[Resources] = None
    mounts: List[Mount] = field(default_factory=list)
    retries: int = 0
    timeout: Optional[str] = None
    app: Optional[str] = None  # set on top-level blueprint jobs only

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"name": self.name}
        if self.app is not None:
            d["app"] = self.app
        d.update(
            image=str(self.image),
            command=[str(c) for c in self.command],
            args=[str(a) for a in self.args],
            env={str(k): str(v) for k, v in self.env.items()},
            resources=None if self.resources is None else self.resources.to_dict(),
            mounts=[m.to_dict() for m in self.mounts],
            retries=int(self.retries),
            timeout=self.timeout,
        )
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Job":
        return cls(
            name=str(d.get("name", "")),
            image=str(d.get("image", "")),
            command=_list(d.get("command"), str),
            args=_list(d.get("args"), str),
            env=_strmap(d.get("env")),
            resources=_opt(d.get("resources"), Resources.from_dict),
            mounts=_list(d.get("mounts"), Mount.from_dict),
            retries=int(d.get("retries", 0)),
            timeout=d.get("timeout"),
            app=d.get("app"),
        )


@dataclass
class Cron:
    """``job`` names a :class:`Job` of the same app (a ``Job`` object is taken by its name)."""

    name: str
    schedule: str
    job: Union[str, Job]
    timezone: str = "UTC"
    concurrency: str = "allow"  # "allow" | "forbid" | "replace"
    app: Optional[str] = None  # set on top-level blueprint crons only

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"name": self.name}
        if self.app is not None:
            d["app"] = self.app
        d.update(schedule=self.schedule, job=_name_of(self.job), timezone=self.timezone,
                 concurrency=self.concurrency)
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Cron":
        return cls(name=str(d.get("name", "")), schedule=str(d.get("schedule", "")), job=str(d.get("job", "")),
                   timezone=d.get("timezone", "UTC"), concurrency=d.get("concurrency", "allow"), app=d.get("app"))


# ── pods and apps ───────────────────────────────────────────────────────────────────────


@dataclass
class Pod:
    name: str
    image: Union[str, Image]
    replicas: int = 1
    resources: Optional[Resources] = None
    placement: Optional[Placement] = None
    command: List[str] = field(default_factory=list)
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    ports: List[int] = field(default_factory=list)
    mounts: List[Mount] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    startup: Optional[HealthCheck] = None
    readiness: Optional[HealthCheck] = None
    liveness: Optional[HealthCheck] = None
    lifecycle: Optional[Lifecycle] = None
    autoscaling: Optional[Autoscaling] = None
    stopped: bool = False  # server-side, set by pod.stop()

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "name": self.name,
            "image": str(self.image),
            "replicas": int(self.replicas),
            "resources": None if self.resources is None else self.resources.to_dict(),
            "placement": None if self.placement is None else self.placement.to_dict(),
            "command": [str(c) for c in self.command],
            "args": [str(a) for a in self.args],
            "env": {str(k): str(v) for k, v in self.env.items()},
            "ports": [int(p) for p in self.ports],
            "mounts": [m.to_dict() for m in self.mounts],
            "depends_on": [_name_of(p) for p in self.depends_on],
            "startup": None if self.startup is None else self.startup.to_dict(),
            "readiness": None if self.readiness is None else self.readiness.to_dict(),
            "liveness": None if self.liveness is None else self.liveness.to_dict(),
            "lifecycle": None if self.lifecycle is None else self.lifecycle.to_dict(),
            "autoscaling": None if self.autoscaling is None else self.autoscaling.to_dict(),
        }
        if self.stopped:
            d["stopped"] = True
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Pod":
        return cls(
            name=str(d.get("name", "")),
            image=str(d.get("image", "")),
            replicas=int(d.get("replicas", 1) if d.get("replicas") is not None else 1),
            resources=_opt(d.get("resources"), Resources.from_dict),
            placement=_opt(d.get("placement"), Placement.from_dict),
            command=_list(d.get("command"), str),
            args=_list(d.get("args"), str),
            env=_strmap(d.get("env")),
            ports=_list(d.get("ports"), int),
            mounts=_list(d.get("mounts"), Mount.from_dict),
            depends_on=_list(d.get("depends_on"), str),
            startup=_opt(d.get("startup"), HealthCheck.from_dict),
            readiness=_opt(d.get("readiness"), HealthCheck.from_dict),
            liveness=_opt(d.get("liveness"), HealthCheck.from_dict),
            lifecycle=_opt(d.get("lifecycle"), Lifecycle.from_dict),
            autoscaling=_opt(d.get("autoscaling"), Autoscaling.from_dict),
            stopped=bool(d.get("stopped", False)),
        )


@dataclass
class App:
    """``secrets`` maps an environment variable name to a :class:`Secret` (or a secret name)."""

    name: str
    pods: List[Pod] = field(default_factory=list)
    volumes: List[Volume] = field(default_factory=list)
    connections: List[Connection] = field(default_factory=list)
    routes: List[Route] = field(default_factory=list)
    jobs: List[Job] = field(default_factory=list)
    crons: List[Cron] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    secrets: Dict[str, Union[str, Secret]] = field(default_factory=dict)
    placement: Placement = field(default_factory=Placement)
    resources: Optional[Capacity] = None  # app quota
    stopped: bool = False  # server-side, set by app.stop()

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "name": self.name,
            "pods": [p.to_dict() for p in self.pods],
            "volumes": [v.to_dict() for v in self.volumes],
            "connections": [c.to_dict() for c in self.connections],
            "routes": [r.to_dict() for r in self.routes],
            "jobs": [j.to_dict() for j in self.jobs],
            "crons": [c.to_dict() for c in self.crons],
            "env": {str(k): str(v) for k, v in self.env.items()},
            "secrets": {str(k): _name_of(v) for k, v in self.secrets.items()},
            "placement": (self.placement or Placement()).to_dict(),
            "resources": None if self.resources is None else self.resources.to_dict(),
        }
        if self.stopped:
            d["stopped"] = True
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "App":
        secrets: Dict[str, Union[str, Secret]] = {k: v for k, v in _strmap(d.get("secrets")).items()}
        return cls(
            name=str(d.get("name", "")),
            pods=_list(d.get("pods"), Pod.from_dict),
            volumes=_list(d.get("volumes"), Volume.from_dict),
            connections=_list(d.get("connections"), Connection.from_dict),
            routes=_list(d.get("routes"), Route.from_dict),
            jobs=_list(d.get("jobs"), Job.from_dict),
            crons=_list(d.get("crons"), Cron.from_dict),
            env=_strmap(d.get("env")),
            secrets=secrets,
            placement=Placement.from_dict(d["placement"]) if isinstance(d.get("placement"), dict) else Placement(),
            resources=_opt(d.get("resources"), Capacity.from_dict),
            stopped=bool(d.get("stopped", False)),
        )


# ── cluster-level resources ─────────────────────────────────────────────────────────────


@dataclass
class Cell:
    """A placement domain inside the one Raft group (should-ship)."""

    name: str
    labels: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "labels": dict(self.labels)}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Cell":
        return cls(name=str(d.get("name", "")), labels=_strmap(d.get("labels")))


@dataclass
class Webhook:
    """Cluster webhook (should-ship). ``secret`` is the HMAC signing secret, by reference."""

    name: str
    url: str
    events: List[str] = field(default_factory=list)
    secret: Optional[Union[Secret, str]] = None
    scope: str = "cluster"  # "cluster" | "daemon"

    def to_dict(self) -> Dict[str, Any]:
        sec = self.secret
        return {
            "name": self.name,
            "url": self.url,
            "events": [str(e) for e in self.events],
            "secret": None if sec is None else (Secret(sec) if isinstance(sec, str) else sec).to_dict(),
            "scope": self.scope,
        }

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Webhook":
        return cls(name=str(d.get("name", "")), url=str(d.get("url", "")), events=_list(d.get("events"), str),
                   secret=_opt(d.get("secret"), Secret.from_dict), scope=d.get("scope", "cluster"))


@dataclass
class MachineAutoscaling:
    """Machine autoscaling (should-ship): asks a provisioner for machines through webhooks."""

    name: str
    cell: Optional[str] = None
    min_machines: int = 0
    max_machines: int = 0
    idle_timeout: str = "10m"
    on_expand: Optional[Webhook] = None
    on_shrink: Optional[Webhook] = None
    paused: bool = False  # server-side, set by cluster.autoscaling.pause

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "name": self.name,
            "cell": None if self.cell is None else _name_of(self.cell),
            "min_machines": int(self.min_machines),
            "max_machines": int(self.max_machines),
            "idle_timeout": self.idle_timeout,
            "on_expand": None if self.on_expand is None else self.on_expand.to_dict(),
            "on_shrink": None if self.on_shrink is None else self.on_shrink.to_dict(),
        }
        if self.paused:
            d["paused"] = True
        return d

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "MachineAutoscaling":
        return cls(
            name=str(d.get("name", "")),
            cell=d.get("cell"),
            min_machines=int(d.get("min_machines", 0)),
            max_machines=int(d.get("max_machines", 0)),
            idle_timeout=d.get("idle_timeout", "10m"),
            on_expand=_opt(d.get("on_expand"), Webhook.from_dict),
            on_shrink=_opt(d.get("on_shrink"), Webhook.from_dict),
            paused=bool(d.get("paused", False)),
        )


@dataclass
class Role:
    """Custom role (should-ship). Built-in roles are ``admin`` and ``read``."""

    name: str
    permissions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "permissions": [str(p) for p in self.permissions]}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, d: Dict[str, Any]) -> "Role":
        return cls(name=str(d.get("name", "")), permissions=_list(d.get("permissions"), str))


# ── blueprint ───────────────────────────────────────────────────────────────────────────

_BP_FIELDS: List[Tuple[str, Any]] = [
    ("cells", Cell),
    ("apps", App),
    ("connections", Connection),
    ("routes", Route),
    ("volumes", Volume),
    ("registries", Registry),
    ("webhooks", Webhook),
    ("autoscaling", MachineAutoscaling),
    ("jobs", Job),
    ("crons", Cron),
]


@dataclass(eq=False)
class Blueprint:
    """The whole desired state. Top-level volumes, routes, jobs and crons name their ``app``."""

    cells: List[Cell] = field(default_factory=list)
    apps: List[App] = field(default_factory=list)
    connections: List[Connection] = field(default_factory=list)
    routes: List[Route] = field(default_factory=list)
    volumes: List[Volume] = field(default_factory=list)
    registries: List[Registry] = field(default_factory=list)
    webhooks: List[Webhook] = field(default_factory=list)
    autoscaling: List[MachineAutoscaling] = field(default_factory=list)
    jobs: List[Job] = field(default_factory=list)
    crons: List[Cron] = field(default_factory=list)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Blueprint) or type(self) is not type(other):
            return False
        if all(getattr(self, name) == getattr(other, name) for name, _ in _BP_FIELDS):
            return True
        # References such as Image and Secret have the same wire meaning as their
        # string form. Preserve the form callers supplied and compare that meaning.
        try:
            return self.to_dict() == other.to_dict()
        except (ValidationError, TypeError, ValueError, AttributeError):
            return False

    def to_dict(self) -> Dict[str, Any]:
        return {name: [x.to_dict() for x in getattr(self, name)] for name, _ in _BP_FIELDS}

    @classmethod
    @_validate_decoded_spec
    def from_dict(cls, data: Dict[str, Any]) -> "Blueprint":
        """Reads blueprint JSON. Unknown fields and values of the wrong JSON type are refused
        here, every one named by its field path; value problems (units, ranges, references)
        are left to :meth:`validate`, which reports them all together."""
        if not isinstance(data, dict):
            raise ValidationError("a blueprint is a JSON object")
        problems: List[str] = []
        _shape("Blueprint", data, "", problems)
        if problems:
            raise ValidationError(_problems_message(problems), errors=problems)
        return cls._decode(data)

    @classmethod
    def _decode(cls, data: Dict[str, Any]) -> "Blueprint":
        token = _LENIENT.set(True)
        try:
            return cls(**{name: _list(data.get(name), kind.from_dict) for name, kind in _BP_FIELDS})
        except (TypeError, ValueError, AttributeError) as e:
            raise ValidationError(f"bad blueprint: {e}") from None
        finally:
            _LENIENT.reset(token)

    @classmethod
    @_validate_decoded_spec
    def _from_response(cls, data: Dict[str, Any]) -> "Blueprint":
        # A newer server may send fields this SDK does not know: read what it knows.
        return cls._decode({name: data[name] for name, _ in _BP_FIELDS if name in data})

    @classmethod
    def load(cls, path: str) -> "Blueprint":
        """Reads a blueprint JSON file (the format of ``nca blueprint apply file.json``)."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            raise ValidationError(f"{path}: not JSON: {e}") from None
        return cls.from_dict(data)

    def save(self, path: str) -> None:
        data = self.to_dict()
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
        except (OSError, ValueError, TypeError) as e:
            raise ValidationError(f"{path}: could not save blueprint: {e}") from None

    def validate(self) -> "Blueprint":
        """Checks what can be checked without the server; raises :class:`ValidationError`
        listing every problem (``.errors``). Returns the blueprint when it is valid."""
        self._validate()
        return self

    def _validate(self, complete: bool = True) -> None:
        try:
            errors = _Validator(self, complete).run()
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ValidationError("invalid blueprint fields") from None
        if errors:
            raise ValidationError(_problems_message(errors), errors=errors)


def _problems_message(errors: List[str]) -> str:
    return errors[0] if len(errors) == 1 else f"{len(errors)} problems: " + "; ".join(errors)


def _at(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


# The JSON shape of each spec, as the daemon's ``types.rs`` reads it: the fields it knows and
# their JSON types. ``null`` is accepted for every field (the SDK reads it as the default).
_STR, _U32, _U16, _NUM, _BOOL, _ANY = "string", "u32", "u16", "number", "bool", "any"
_STRS, _PORTS, _STRMAP = ("list", _STR), ("list", _U16), "strmap"


def _of(kind: str) -> Tuple[str, str]:
    return ("obj", kind)


def _many(kind: str) -> Tuple[str, Tuple[str, str]]:
    return ("list", ("obj", kind))


_CAPACITY = {"cpu": _NUM, "memory": _STR, "gpu": _U32, "disk": _STR}
_SHAPES: Dict[str, Dict[str, Any]] = {
    "Blueprint": {name: _many(kind.__name__) for name, kind in _BP_FIELDS},
    "Cell": {"name": _STR, "labels": _STRMAP},
    "App": {"name": _STR, "pods": _many("Pod"), "volumes": _many("Volume"),
            "connections": _many("Connection"), "routes": _many("Route"), "jobs": _many("Job"),
            "crons": _many("Cron"), "env": _STRMAP, "secrets": _STRMAP, "placement": _of("Placement"),
            "resources": _of("Capacity"), "stopped": _BOOL},
    "Pod": {"name": _STR, "image": _STR, "replicas": _U32, "resources": _of("Resources"),
            "placement": _of("Placement"), "command": _STRS, "args": _STRS, "env": _STRMAP,
            "ports": _PORTS, "mounts": _many("Mount"), "depends_on": _STRS,
            "startup": _of("HealthCheck"), "readiness": _of("HealthCheck"),
            "liveness": _of("HealthCheck"), "lifecycle": _of("Lifecycle"),
            "autoscaling": _of("Autoscaling"), "stopped": _BOOL},
    "Capacity": dict(_CAPACITY),
    "Resources": dict(_CAPACITY, requests=_of("Capacity"), limits=_of("Capacity")),
    "Placement": {"isolation": _STR, "strategy": _STR, "distinct_machines": _BOOL, "cells": _STRS,
                  "selector": _of("MachineSelector")},
    "MachineSelector": {"labels": _STRMAP, "architecture": _STR},
    "Lifecycle": {"on_start": _STRS, "on_drain": _STRS, "on_stop": _STRS, "grace_period": _STR,
                  "drain_timeout": _STR},
    "Autoscaling": {"min_replicas": _U32, "max_replicas": _U32, "metrics": _many("Metric"),
                    "cooldown": _STR, "idle_timeout": _STR, "paused": _BOOL},
    "Volume": {"name": _STR, "app": _STR, "type": _STR, "scope": _STR, "size": _STR,
               "driver": _of("StorageDriver"), "retain": _BOOL},
    "Mount": {"volume": _STR, "path": _STR, "read_only": _BOOL},
    "Connection": {"name": _STR, "source": _STR, "target": _STR, "ports": _PORTS, "protocol": _STR,
                   "bidirectional": _BOOL},
    "Route": {"name": _STR, "app": _STR, "domain": _STR, "target": _STR, "https": "https", "path": _STR},
    "Job": {"name": _STR, "app": _STR, "image": _STR, "command": _STRS, "args": _STRS, "env": _STRMAP,
            "resources": _of("Resources"), "mounts": _many("Mount"), "retries": _U32, "timeout": _STR},
    "Cron": {"name": _STR, "app": _STR, "schedule": _STR, "job": _STR, "timezone": _STR,
             "concurrency": _STR},
    "Registry": {"name": _STR, "url": _STR, "auth": _ANY},
    "Webhook": {"name": _STR, "url": _STR, "events": _STRS, "secret": _ANY, "scope": _STR},
    "MachineAutoscaling": {"name": _STR, "cell": _STR, "min_machines": _U32, "max_machines": _U32,
                           "idle_timeout": _STR, "on_expand": _of("Webhook"), "on_shrink": _of("Webhook"),
                           "paused": _BOOL},
}
# Fields that depend on a tag: a health check by its type, a metric by its type.
_PROBE_FIELDS = {"http": {"path": _STR, "port": _U16}, "tcp": {"port": _U16}, "exec": {"command": _STRS}}
_PROBE_BASE = {"type": _STR, "interval": _STR, "timeout": _STR, "retries": _U32}
_METRIC_FIELDS = {"cpu": {}, "memory": {}, "custom": {"name": _STR}}
_METRIC_BASE = {"type": _STR, "target": _NUM}


def _type_problem(kind: Any, value: Any) -> Optional[str]:
    if value is None or kind == _ANY:
        return None
    integer = isinstance(value, int) and not isinstance(value, bool)
    if kind == _STR:
        ok = isinstance(value, str)
    elif kind == _BOOL:
        ok = isinstance(value, bool)
    elif kind == _NUM:
        ok = integer or isinstance(value, float)
    elif kind == _U32:
        if integer and not 0 <= value <= 2**32 - 1:
            return f"{value} is out of range (0 to {2**32 - 1})"
        ok = integer
    elif kind == _U16:
        if integer and not 0 <= value <= 65535:
            return f"{value} is out of range (0 to 65535)"
        ok = integer
    elif kind == "https":
        ok = isinstance(value, (bool, str))
    elif kind == _STRMAP:
        ok = isinstance(value, dict)
    elif isinstance(kind, tuple) and kind[0] == "list":
        ok = isinstance(value, list)
    elif isinstance(kind, tuple) and kind[0] == "obj":
        ok = isinstance(value, dict)
    else:
        ok = True
    if ok:
        return None
    expected = {_STR: "a string", _BOOL: "a boolean", _NUM: "a number", _U32: "a non-negative integer",
                _U16: "an integer port", "https": "a boolean or a string", _STRMAP: "an object of strings"}
    what = expected.get(kind) if isinstance(kind, str) else ("a list" if kind[0] == "list" else "an object")
    return f"expected {what}, got {type(value).__name__}"


def _shape(kind_name: str, data: Dict[str, Any], path: str, out: List[str]) -> None:
    """Appends every unknown field and wrong JSON type under ``data`` to ``out``."""
    if kind_name == "HealthCheck":
        tag = data.get("type")
        extra = _PROBE_FIELDS.get(tag) if isinstance(tag, str) else None
        fields = dict(_PROBE_BASE, **(extra if extra is not None else
                                      {k: v for x in _PROBE_FIELDS.values() for k, v in x.items()}))
    elif kind_name == "Metric":
        tag = data.get("type")
        extra = _METRIC_FIELDS.get(tag) if isinstance(tag, str) else None
        fields = dict(_METRIC_BASE, **(extra if extra is not None else {"name": _STR}))
    elif kind_name == "StorageDriver":
        fields = {k: _STR for k in data}
    else:
        fields = _SHAPES[kind_name]
    for key, value in data.items():
        at = _at(path, str(key))
        if key not in fields:
            out.append(f"{at}: unknown field")
            continue
        _value_shape(fields[key], value, at, out)


def _value_shape(kind: Any, value: Any, at: str, out: List[str]) -> None:
    problem = _type_problem(kind, value)
    if problem is not None:
        out.append(f"{at}: {problem}")
        return
    if value is None:
        return
    if kind == _STRMAP:
        for k, v in value.items():
            if v is not None and not isinstance(v, str):
                out.append(f"{at}.{k}: expected a string, got {type(v).__name__}")
    elif isinstance(kind, tuple) and kind[0] == "list":
        for i, item in enumerate(value):
            if item is None:
                out.append(f"{at}[{i}]: expected a value, got null")
            else:
                _value_shape(kind[1], item, f"{at}[{i}]", out)
    elif isinstance(kind, tuple) and kind[0] == "obj":
        _shape(kind[1], value, at, out)


# ── cron schedules, as the daemon reads them (the ``cron`` crate, 5, 6 or 7 fields) ──

_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
_DAYS = {d: i for i, d in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"), 1)}
_CRON_YEARS = (1970, 2100)


def _crontab_dow(text: str) -> Optional[str]:
    """Classic crontab day of week (0-7, 0 and 7 Sunday) to the cron crate's (1-7, 1 Sunday)."""
    def day(t: str) -> Tuple[bool, Optional[int]]:
        if t and t.isascii() and t.isdigit():
            n = int(t)
            return (n <= 7, n % 7 + 1)
        return (True, None)

    out: List[str] = []
    for item in text.split(","):
        base, slash, step = item.partition("/")
        suffix = f"/{step}" if slash else ""
        if base in ("*", "?"):
            out.append(base + suffix)
            continue
        if "-" in base:
            a, _, b = base.partition("-")
            (ok_a, x), (ok_b, y) = day(a), day(b)
            if not (ok_a and ok_b):
                return None
            if x is not None and y is not None:
                if y < x:
                    out += [f"{x}-7{suffix}", "1"]
                else:
                    out.append(f"{x}-{y}{suffix}")
            elif x is None and y is None:
                out.append(item)
            else:
                return None
        else:
            ok, x = day(base)
            if not ok:
                return None
            out.append(item if x is None else f"{x}{suffix}")
    return ",".join(out)


def _cron_field(text: str, low: int, high: int, names: Dict[str, int]) -> Optional[Set[int]]:
    def value(t: str) -> Optional[int]:
        if t.isascii() and t.isdigit():
            return int(t)
        return names.get(t.upper())

    out: Set[int] = set()
    for item in text.split(","):
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not (step_text.isascii() and step_text.isdigit()) or int(step_text) == 0:
                return None
            step = int(step_text)
        if base in ("*", "?"):
            first, last = low, high
        elif "-" in base:
            a, _, b = base.partition("-")
            first, last = value(a), value(b)  # type: ignore[assignment]
            if first is None or last is None or first > last:
                return None
        else:
            first = value(base)  # type: ignore[assignment]
            if first is None:
                return None
            last = high if slash else first
        if not (low <= first <= high and low <= last <= high):
            return None
        out.update(range(first, last + 1, step))
    return out


def _cron_problem(schedule: Any, today: Optional[datetime.date] = None) -> Optional[str]:
    """Why the daemon would refuse ``schedule``: not a cron expression, or it never occurs."""
    if not isinstance(schedule, str):
        return f"schedule {schedule!r} is not a cron expression"
    fields = schedule.split()
    if len(fields) == 5:
        dow = _crontab_dow(fields[4])
        if dow is None:
            return f"schedule {schedule!r} is not a cron expression"
        fields = ["0"] + fields[:4] + [dow]
    if len(fields) not in (6, 7):
        return f"schedule {schedule!r} is not a cron expression (5, 6 or 7 fields)"
    limits = ((0, 59, {}), (0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, _MONTHS), (1, 7, _DAYS),
              (_CRON_YEARS[0], _CRON_YEARS[1], {}))
    sets = [_cron_field(f, lo, hi, names) for f, (lo, hi, names) in zip(fields, limits)]
    if any(x is None for x in sets):
        return f"schedule {schedule!r} is not a cron expression"
    years = sets[6] if len(sets) == 7 else set(range(*_CRON_YEARS)) | {_CRON_YEARS[1]}
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    days, months, weekdays = sorted(sets[3]), sorted(sets[4]), sets[5]  # type: ignore[arg-type]
    for year in sorted(y for y in years if y >= today.year):  # type: ignore[union-attr]
        for month in months:
            if (year, month) < (today.year, today.month):
                continue
            last = calendar.monthrange(year, month)[1]
            for day in days:
                if day > last:
                    break
                date = datetime.date(year, month, day)
                if date >= today and date.isoweekday() % 7 + 1 in weekdays:  # type: ignore[operator]
                    return None
    return f"schedule {schedule!r} never occurs"


@functools.lru_cache(maxsize=1)
def _time_zones() -> frozenset:
    try:
        import zoneinfo

        return frozenset(zoneinfo.available_timezones())
    except Exception:  # no time zone database: the server decides
        return frozenset()


# ── validation ──────────────────────────────────────────────────────────────────────────

_ENUMS = {
    "isolation": {"shared", "app", "pod"},
    "strategy": {"pack", "spread"},
    "volume type": {"ephemeral", "memory", "persistent", "shared"},
    "volume scope": {"pod", "machine", "app", "cluster"},
    "protocol": {"tcp", "udp"},
    "concurrency": {"allow", "forbid", "replace"},
    "health check type": {"http", "tcp", "exec"},
    "metric type": {"cpu", "memory", "custom"},
    "webhook scope": {"cluster", "daemon"},
}


def _wire_spec(spec: Any) -> Dict[str, Any]:
    """Validate local fields before sending a spec that may reference existing resources."""
    app_fields = ((Pod, "pods"), (Volume, "volumes"), (Route, "routes"),
                  (Job, "jobs"), (Cron, "crons"))
    root_fields = ((Cell, "cells"), (Registry, "registries"), (Connection, "connections"),
                   (Webhook, "webhooks"), (MachineAutoscaling, "autoscaling"))
    if isinstance(spec, Blueprint):
        spec._validate(complete=False)
    elif isinstance(spec, App):
        Blueprint(apps=[spec])._validate(complete=False)
    elif isinstance(spec, Role):
        if not is_valid_name(spec.name):
            raise ValidationError("bad role.name")
    else:
        for kind, field_name in app_fields:
            if isinstance(spec, kind):
                app = App("validation")
                setattr(app, field_name, [spec])
                Blueprint(apps=[app])._validate(complete=False)
                break
        else:
            for root_kind, field_name in root_fields:
                if isinstance(spec, root_kind):
                    blueprint = Blueprint()
                    setattr(blueprint, field_name, [spec])
                    blueprint._validate(complete=False)
                    break
    serialize = getattr(spec, "to_dict", None)
    if not callable(serialize):
        raise ValidationError("expected a serializable SDK specification")
    try:
        body = serialize()
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise ValidationError("invalid specification fields") from None
    if not isinstance(body, dict):
        raise ValidationError("expected a specification object")
    return body


class _Validator:
    """Every problem a blueprint shows without the server, each named by its JSON field path
    (``apps[0].pods[1].readiness.interval``) as the daemon names it."""

    def __init__(self, bp: Blueprint, complete: bool) -> None:
        self.bp = bp
        self.complete = complete
        self.errors: List[str] = []
        self.claims: Dict[Tuple[str, str], str] = {}

    def err(self, where: str, msg: str) -> None:
        self.errors.append(f"{where}: {msg}")

    def name(self, where: str, n: Any) -> None:
        if not is_valid_name(n):
            self.err(where, f"bad name {n!r} (lower-case letters, digits and '-', at most 63)")

    def unique(self, entries: Iterable[Tuple[str, Any]]) -> None:
        seen: Dict[str, str] = {}
        for path, x in entries:
            n = getattr(x, "name", None)
            if not isinstance(n, str):
                continue
            if n in seen:
                self.err(path + ".name", f"duplicate name {n!r} (also {seen[n]})")
            else:
                seen[n] = path

    def enum(self, where: str, what: str, v: Any) -> None:
        if not isinstance(v, str) or v not in _ENUMS[what]:
            self.err(where, f"bad {what} {v!r} (one of {', '.join(sorted(_ENUMS[what]))})")

    def duration(self, where: str, v: Any, optional: bool = True, positive: bool = False) -> None:
        if v is None and optional:
            return
        try:
            seconds = parse_duration(v)
        except ValidationError:
            self.err(where, f"bad duration {v!r}")
            return
        if positive and seconds <= 0:
            self.err(where, f"duration {v!r} must be greater than zero")

    def size(self, where: str, v: Any) -> None:
        if v is None:
            return
        try:
            parse_size(v)
        except ValidationError:
            self.err(where, f"bad size {v!r}")

    def cpu(self, where: str, v: Any) -> None:
        if v is None:
            return
        try:
            _cpu(v)
        except ValidationError as error:
            self.err(where, error.message)

    def capacity(self, where: str, c: Optional[Union[Capacity, Resources]]) -> None:
        if c is None:
            return
        self.cpu(where + ".cpu", c.cpu)
        self.size(where + ".memory", c.memory)
        self.size(where + ".disk", c.disk)
        if not isinstance(c.gpu, int) or isinstance(c.gpu, bool) or c.gpu < 0:
            self.err(where + ".gpu", f"gpu must be a non-negative integer, got {c.gpu!r}")
        if isinstance(c, Resources):
            self.capacity(where + ".requests", c.requests)
            self.capacity(where + ".limits", c.limits)
            self.requests_within_limits(where, c)

    def requests_within_limits(self, where: str, r: Resources) -> None:
        # The daemon refuses a request above its limit (the simple form sets both).
        def pick(side: Optional[Capacity], field: str, parse: Callable[[Any], float]) -> Optional[float]:
            for value in (getattr(side, field, None) if side else None, getattr(r, field)):
                if value is None:
                    continue
                try:
                    return parse(value)
                except (ValidationError, TypeError, ValueError):
                    return None
            return None

        for field, parse in (("cpu", lambda v: float(_cpu(v))), ("memory", lambda v: float(parse_size(v)))):
            request = pick(r.requests, field, parse)
            limit = pick(r.limits, field, parse)
            if request is not None and limit is not None and request > limit:
                self.err(f"{where}.requests.{field}", f"{field} requests are above limits at {where}.limits.{field}")

    def port(self, where: str, p: Any) -> None:
        if isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 65535:
            self.err(where, f"bad port {p!r}")

    def placement(self, where: str, p: Optional[Placement]) -> None:
        if p is None:
            return
        self.enum(where + ".isolation", "isolation", p.isolation)
        self.enum(where + ".strategy", "strategy", p.strategy)

    def health(self, where: str, h: Optional[HealthCheck]) -> None:
        if h is None:
            return
        self.enum(where + ".type", "health check type", h.type)
        if h.type == "http" and not (isinstance(h.path, str) and h.path.startswith("/")):
            self.err(where + ".path", f"http check path must start with '/', got {h.path!r}")
        if h.type == "tcp" or (h.type == "http" and h.port is not None):
            self.port(where + ".port", h.port)
        if h.type == "exec" and not h.command:
            self.err(where + ".command", "exec check needs a command")
        self.duration(where + ".interval", h.interval, optional=False, positive=True)
        self.duration(where + ".timeout", h.timeout, optional=False, positive=True)
        if isinstance(h.retries, bool) or not isinstance(h.retries, int) or h.retries < 1:
            self.err(where + ".retries", f"retries must be an integer of at least 1, got {h.retries!r}")

    def mounts(self, where: str, mounts: List[Mount], volumes: Set[str]) -> None:
        for k, m in enumerate(mounts):
            mw = f"{where}.mounts[{k}]"
            v = _name_of(m.volume)
            if self.complete and v not in volumes:
                self.err(mw + ".volume", f"mount of unknown volume {v!r}")
            if not (isinstance(m.path, str) and m.path.startswith("/")):
                self.err(mw + ".path", f"mount path must be absolute, got {m.path!r}")

    def environment(self, where: str, env: Dict[str, str]) -> None:
        for key, value in env.items():
            path = f"{where}.env[{key!r}]"
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                self.err(path, "invalid environment variable name")
            elif not isinstance(value, str) or "\0" in value:
                self.err(path, "environment value must be text without NUL")
            else:
                try:
                    size = len(value.encode("utf-8"))
                    if self.complete:
                        size += len(key.encode("utf-8")) + 2
                except UnicodeEncodeError:
                    self.err(path, "environment entry is not valid UTF-8")
                    continue
                if size > 128 << 10:
                    self.err(path, "environment text exceeds the 128 KiB limit")

    def run(self) -> List[str]:
        bp = self.bp
        apps: Dict[str, App] = {}
        for a in bp.apps:
            if isinstance(a.name, str):
                apps.setdefault(a.name, a)
        self.unique((f"apps[{i}]", a) for i, a in enumerate(bp.apps))
        self.unique((f"cells[{i}]", c) for i, c in enumerate(bp.cells))
        self.unique((f"registries[{i}]", r) for i, r in enumerate(bp.registries))
        self.unique((f"webhooks[{i}]", w) for i, w in enumerate(bp.webhooks))
        self.unique((f"autoscaling[{i}]", a) for i, a in enumerate(bp.autoscaling))
        for i, c in enumerate(bp.cells):
            self.name(f"cells[{i}].name", c.name)
        for i, r in enumerate(bp.registries):
            rw = f"registries[{i}]"
            self.name(rw + ".name", r.name)
            if not r.url:
                self.err(rw + ".url", "needs a url")
            if r.auth is not None:
                try:
                    r.auth.to_dict()
                except ValidationError as error:
                    self.err(rw + ".auth", error.message)
        for i, w in enumerate(bp.webhooks):
            self.webhook(f"webhooks[{i}]", w)
        for i, m in enumerate(bp.autoscaling):
            where = f"autoscaling[{i}]"
            self.name(where + ".name", m.name)
            self.duration(where + ".idle_timeout", m.idle_timeout, optional=False)
            if m.min_machines < 0:
                self.err(where + ".min_machines", f"min_machines must be >= 0, got {m.min_machines!r}")
            if m.max_machines < 0:
                self.err(where + ".max_machines", f"max_machines must be >= 0, got {m.max_machines!r}")
            elif m.max_machines and m.max_machines < m.min_machines:
                # max_machines 0 sets no upper bound.
                self.err(where + ".min_machines",
                         f"min_machines {m.min_machines} is above {where}.max_machines {m.max_machines}")
            for hook_name in ("on_expand", "on_shrink"):
                hook = getattr(m, hook_name)
                if hook is not None:
                    self.webhook(f"{where}.{hook_name}", hook)

        # top-level children name their app
        top: Dict[str, Dict[str, List[Tuple[str, Any]]]] = {}
        for kind in ("volumes", "routes", "jobs", "crons"):
            for k, x in enumerate(getattr(bp, kind)):
                where = f"{kind}[{k}]"
                if x.app is None:
                    self.err(where + ".app", "a top-level entry must name its app")
                elif not isinstance(x.app, str):
                    self.err(where + ".app", f"bad app name {x.app!r}")
                else:
                    if self.complete and x.app not in apps:
                        self.err(where + ".app", f"unknown app {x.app!r}")
                    top.setdefault(x.app, {}).setdefault(kind, []).append((where, x))

        for i, a in enumerate(bp.apps):
            self.app(f"apps[{i}]", a, top.get(a.name, {}) if isinstance(a.name, str) else {}, apps)
        for app_name in sorted(top.keys() - apps.keys()):
            entries = top[app_name]
            first = min(path for found in entries.values() for path, _ in found)
            self.app(None, App(app_name), entries, apps, name_at=first + ".app")
        for i, connection in enumerate(bp.connections):
            self.connection(f"connections[{i}]", connection, apps)
        return self.errors

    def webhook(self, where: str, w: Webhook) -> None:
        self.name(where + ".name", w.name)
        if not (isinstance(w.url, str) and w.url.startswith(("http://", "https://"))):
            self.err(where + ".url", f"url must be http(s), got {w.url!r}")
        self.enum(where + ".scope", "webhook scope", w.scope)

    def connection(self, where: str, c: Connection, apps: Dict[str, App]) -> None:
        for side, end in (("source", c.source), ("target", c.target)):
            at = f"{where}.{side}"
            app, _, pod = str(end).partition("/")
            self.name(at, app)
            if pod:
                self.name(at, pod)
            if app not in apps:
                if self.complete:
                    self.err(at, f"unknown app {app!r}")
            elif self.complete and pod and pod not in {p.name for p in apps[app].pods}:
                self.err(at, f"unknown pod {end!r}")
        for k, p in enumerate(c.ports):
            self.port(f"{where}.ports[{k}]", p)
        self.enum(where + ".protocol", "protocol", c.protocol)

    def app(self, w: Optional[str], a: App, extra: Dict[str, List[Tuple[str, Any]]], apps: Dict[str, App],
            name_at: Optional[str] = None) -> None:
        def own(kind: str) -> List[Tuple[str, Any]]:
            if w is None:
                return []
            return [(f"{w}.{kind}[{i}]", x) for i, x in enumerate(getattr(a, kind))]

        if w is not None:
            self.name(w + ".name", a.name)
            self.placement(w + ".placement", a.placement)
            self.capacity(w + ".resources", a.resources)
            self.environment(w, a.env)
            for env in a.secrets:
                if not env or "=" in env:
                    self.err(f"{w}.secrets[{env!r}]", f"bad environment variable name {env!r}")
        else:
            self.name(name_at or "app", a.name)
        volumes = own("volumes") + extra.get("volumes", [])
        routes = own("routes") + extra.get("routes", [])
        jobs = own("jobs") + extra.get("jobs", [])
        crons = own("crons") + extra.get("crons", [])
        pods = own("pods")
        for entries in (pods, volumes, routes, jobs, crons):
            self.unique(entries)
        vol_names = {v.name for _, v in volumes if isinstance(v.name, str)}
        pod_map: Dict[str, Pod] = {}
        for _, p in pods:
            if isinstance(p.name, str):
                pod_map.setdefault(p.name, p)
        job_names = {j.name for _, j in jobs if isinstance(j.name, str)}

        for vw, v in volumes:
            self.name(vw + ".name", v.name)
            self.enum(vw + ".type", "volume type", v.type)
            self.enum(vw + ".scope", "volume scope", v.scope)
            self.size(vw + ".size", v.size)
            if v.driver.name == "hostpath" and not v.driver.config.get("path", "").startswith("/"):
                self.err(vw + ".driver.path", "hostpath driver needs an absolute path=")
        for pw, p in pods:
            self.name(pw + ".name", p.name)
            if not str(p.image).strip():
                self.err(pw + ".image", "needs an image")
            if isinstance(p.replicas, bool) or not isinstance(p.replicas, int) or not 0 <= p.replicas <= 2**32 - 1:
                self.err(pw + ".replicas", f"replicas must be a non-negative integer, got {p.replicas!r}")
            elif p.replicas and is_valid_name(p.name) and len(f"{p.name}-{p.replicas - 1}") > 63:
                self.err(pw + ".replicas", "pod name and replica ordinal exceed 63 characters")
            self.environment(pw, p.env)
            self.capacity(pw + ".resources", p.resources)
            self.placement(pw + ".placement", p.placement)
            seen_ports: Set[Any] = set()
            for k, port in enumerate(p.ports):
                self.port(f"{pw}.ports[{k}]", port)
                if port in seen_ports:
                    self.err(f"{pw}.ports[{k}]", f"port {port!r} is declared twice")
                seen_ports.add(port)
            self.mounts(pw, p.mounts, vol_names)
            for k, dep in enumerate(p.depends_on):
                d = _name_of(dep)
                if d == p.name:
                    self.err(f"{pw}.depends_on[{k}]", "depends on itself")
                elif self.complete and d not in pod_map:
                    self.err(f"{pw}.depends_on[{k}]", f"depends on unknown pod {d!r}")
            for kind in ("startup", "readiness", "liveness"):
                self.health(f"{pw}.{kind}", getattr(p, kind))
            if p.lifecycle is not None:
                self.duration(pw + ".lifecycle.grace_period", p.lifecycle.grace_period, optional=False)
                self.duration(pw + ".lifecycle.drain_timeout", p.lifecycle.drain_timeout, optional=False)
            if p.autoscaling is not None:
                s = p.autoscaling
                aw = pw + ".autoscaling"
                if s.min_replicas < 0 or s.max_replicas < s.min_replicas:
                    self.err(aw + ".min_replicas", "needs 0 <= min_replicas <= max_replicas")
                self.duration(aw + ".cooldown", s.cooldown, optional=False)
                self.duration(aw + ".idle_timeout", s.idle_timeout)
                for k, m in enumerate(s.metrics):
                    self.enum(f"{aw}.metrics[{k}].type", "metric type", m.type)
                    if m.type == "custom" and not m.name:
                        self.err(f"{aw}.metrics[{k}].name", "a custom metric needs a name")
        if w is not None:
            self.cycles(w + ".pods", pod_map)
        for rw, r in routes:
            self.name(rw + ".name", r.name)
            if not r.domain:
                self.err(rw + ".domain", "needs a domain")
            pod, sep, port_text = str(r.target).rpartition(":")
            if not sep or not is_valid_name(pod) or (self.complete and pod not in pod_map):
                self.err(rw + ".target", f"target {r.target!r} is not 'pod:port' of a pod in this app")
            elif not port_text.isascii() or not port_text.isdigit() or len(port_text) > 5:
                self.err(rw + ".target", f"target {r.target!r} has a bad port")
            else:
                self.port(rw + ".target", int(port_text))
                if self.complete and int(port_text) not in pod_map[pod].ports:
                    self.err(rw + ".target", f"pod {pod!r} does not declare port {port_text}")
            claim = (str(r.domain).lower(), str(r.path))
            if claim in self.claims:
                self.err(rw + ".domain", f"{self.claims[claim]} already claims domain {claim[0]!r} path {claim[1]!r}")
            else:
                self.claims[claim] = rw
            if r.https not in (True, False, "internal"):
                self.err(rw + ".https", f"https must be True, False or 'internal', got {r.https!r}")
            if not str(r.path).startswith("/"):
                self.err(rw + ".path", f"path must start with '/', got {r.path!r}")
        for jw, j in jobs:
            self.name(jw + ".name", j.name)
            if not str(j.image).strip():
                self.err(jw + ".image", "needs an image")
            if isinstance(j.retries, bool) or not isinstance(j.retries, int) or j.retries < 0:
                self.err(jw + ".retries", f"retries must be a non-negative integer, got {j.retries!r}")
            self.duration(jw + ".timeout", j.timeout, positive=True)
            self.capacity(jw + ".resources", j.resources)
            self.environment(jw, j.env)
            self.mounts(jw, j.mounts, vol_names)
        for cw, c in crons:
            self.name(cw + ".name", c.name)
            problem = _cron_problem(c.schedule)
            if problem is not None:
                self.err(cw + ".schedule", problem)
            zones = _time_zones()
            if c.timezone not in ("", None) and (
                not isinstance(c.timezone, str) or (zones and c.timezone not in zones and c.timezone != "UTC")
            ):
                self.err(cw + ".timezone", f"unknown time zone {c.timezone!r}")
            if self.complete and _name_of(c.job) not in job_names:
                self.err(cw + ".job", f"unknown job {_name_of(c.job)!r}")
            self.enum(cw + ".concurrency", "concurrency", c.concurrency)
        if w is not None:
            for k, c in enumerate(a.connections):
                self.connection(f"{w}.connections[{k}]", c, apps)

    def cycles(self, where: str, pods: Dict[str, Pod]) -> None:
        state: Dict[str, int] = {}

        def visit(n: str) -> bool:
            state[n] = 1
            for d in pods[n].depends_on:
                d = _name_of(d)
                if d not in pods or d == n:
                    continue
                if state.get(d) == 1 or (state.get(d) is None and visit(d)):
                    return True
            state[n] = 2
            return False

        for n in pods:
            if state.get(n) is None and visit(n):
                self.err(where, "depends_on has a cycle")
                return
