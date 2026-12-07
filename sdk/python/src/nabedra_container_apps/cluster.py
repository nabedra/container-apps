"""``Cluster``: the entry point. Plan: SDK reference ("cluster")."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from ._version import __version__
from .credentials import Credentials, context_endpoints, lookup_context, read_contexts, write_contexts
from .errors import ContainerAppsError, ValidationError
from .handles import (
    AppCollection,
    AutoscalingCollection,
    BlueprintCollection,
    CellHandle,
    Collection,
    CronHandle,
    EventCollection,
    ImageCollection,
    JobRun,
    MachineCollection,
    RegistryCollection,
    ResourceHandle,
    SecretCollection,
    TokenCollection,
    VolumeHandle,
    Watch,
    WebhookCollection,
    _ChildSpan,
    _PodSpan,
    _READY_STATES,
    _deadline,
    _wait,
)
from .specs import Blueprint, Cell, Connection, Role
from .status import ClusterResources, ClusterStatus, Plan, Revision
from .transport import DEFAULT_TIMEOUT, Transport

__all__ = ["Cluster"]


class Cluster:
    """A connection to one cluster. Stateless: the cluster keeps all state, so the client may
    disconnect at any time, also in the middle of a rollout."""

    def __init__(self, endpoints: List[str], credentials: Credentials, timeout: float = DEFAULT_TIMEOUT) -> None:
        self._transport = Transport(endpoints, credentials, timeout)
        self.endpoints = list(self._transport.endpoints)
        self.credentials = credentials
        self.blueprint = BlueprintCollection(self)
        self.cells = Collection[CellHandle](self, "/v1/cells", Cell, CellHandle)
        self.machines = MachineCollection(self)
        self.apps = AppCollection(self)
        self.pods = _PodSpan(self)
        self.registries = RegistryCollection(self)
        self.images = ImageCollection(self)
        self.connections = Collection[ResourceHandle](self, "/v1/connections", Connection, name_of=lambda c: c.id)
        self.routes = _ChildSpan[ResourceHandle](self, "routes")
        self.volumes = _ChildSpan[VolumeHandle](self, "volumes")
        self.jobs = _ChildSpan[JobRun](self, "jobs")
        self.crons = _ChildSpan[CronHandle](self, "crons")
        self.events = EventCollection(self)
        self.webhooks = WebhookCollection(self)
        self.autoscaling = AutoscalingCollection(self)
        self.secrets = SecretCollection(self)
        self.tokens = TokenCollection(self)
        self.roles = Collection[ResourceHandle](self, "/v1/roles", Role)

    # ── connecting ───────────────────────────────────────────────────────────────────
    @classmethod
    def connect(cls, endpoints: Union[str, List[str]], credentials: Credentials,
                timeout: float = DEFAULT_TIMEOUT) -> "Cluster":
        """Connects to an authenticated endpoint and checks machine version compatibility."""
        return cls._connect(endpoints, credentials, timeout)

    @classmethod
    def _connect(cls, endpoints: Union[str, List[str]], credentials: Credentials, timeout: float,
                 deadline: Optional[float] = None) -> "Cluster":
        try:
            addresses = [endpoints] if isinstance(endpoints, str) else list(endpoints)
        except TypeError:
            raise ValidationError("endpoints must be a string or an iterable of addresses") from None
        if not isinstance(credentials, Credentials):
            raise ValidationError("credentials must be a Credentials object")
        cluster = cls(addresses, credentials, timeout)
        try:
            with cluster._transport._before(deadline):
                cluster.status()
                sdk_major = __version__.split(".", 1)[0]
                for machine in cluster.machines.list():
                    version = machine.daemon_version
                    if not isinstance(version, str) or version.split(".", 1)[0] != sdk_major:
                        raise ContainerAppsError(
                            f"SDK {__version__} is incompatible with daemon {version} on machine {machine.id}"
                        )
        except ContainerAppsError:
            cluster.disconnect()
            raise
        return cluster

    @classmethod
    def wait_for(cls, endpoints: Union[str, List[str]], credentials: Credentials,
                 timeout: Union[str, int, float, None] = "5m") -> "Cluster":
        """Retries :meth:`connect` until the cluster answers (for scripts that start it)."""
        deadline = _deadline(timeout)
        return _wait(lambda: cls._connect(endpoints, credentials, DEFAULT_TIMEOUT, deadline), deadline,
                     lambda: f"timed out waiting for endpoints {endpoints!r}", delay=0.5, growth=1.5)

    @classmethod
    def load_profile(cls, name: Optional[str] = None) -> "Cluster":
        """Connects with a profile of ``~/.config/nca/contexts.json`` (shared with ``nca context``)."""
        ctx = lookup_context(name)
        return cls.connect(context_endpoints(ctx), Credentials.from_token(ctx["token"], ca=ctx.get("ca_pem")))

    def save_profile(self, name: str) -> None:
        data = read_contexts()
        data["contexts"][name] = {
            "endpoint": self.endpoints[0],
            "endpoints": list(self.endpoints),
            "token": self.credentials.token,
            "ca_pem": self.credentials.ca_pem(),
        }
        if not data.get("current"):
            data["current"] = name
        write_contexts(data)

    def disconnect(self) -> None:
        self._transport.close()

    def __enter__(self) -> "Cluster":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.disconnect()

    # ── cluster calls ────────────────────────────────────────────────────────────────
    def status(self) -> ClusterStatus:
        return ClusterStatus.from_dict(self._transport.get("/v1/status"))

    def resources(self) -> ClusterResources:
        return ClusterResources.from_dict(self._transport.get("/v1/resources"))

    def metrics(self) -> Dict[str, Any]:
        return self._transport.get("/v1/metrics") or {}

    def plan(self, blueprint: Blueprint) -> Plan:
        """What applying ``blueprint`` would change. Mutates nothing."""
        return self.blueprint.plan(blueprint)

    def apply(self, blueprint: Blueprint, expected_revision: Optional[int] = None, prune: bool = False) -> Revision:
        """Commits the blueprint as a new revision and returns; the cluster converges on its own.
        ``expected_revision`` fails with ``ConflictError`` if another revision was committed."""
        return self.blueprint.apply(blueprint, expected_revision=expected_revision, prune=prune)

    def watch(self, events: Optional[List[str]] = None, cursor: Optional[int] = None) -> Watch:
        """Committed events after ``cursor``, as they happen. Also usable with ``async for``."""
        return Watch(self, events, cursor)

    def wait_ready(self, timeout: Union[str, int, float, None] = None) -> None:
        """Waits until every pod that is not stopped has all its replicas ``Ready``/``Running``."""
        deadline = _deadline(timeout)
        pending: List[str] = []

        def ready() -> Optional[bool]:
            nonlocal pending
            with self._transport._before(deadline):
                pending = self._not_ready()
            return True if not pending else None

        _wait(ready, deadline, lambda: f"not ready after {timeout}: {', '.join(pending[:10])}", delay=1.0,
              is_closed=lambda: self._transport.closed)

    def _not_ready(self) -> List[str]:
        pending: List[str] = []
        for app in self.apps.list():
            if app.spec is not None and app.spec.stopped:
                continue
            for pod in app.pods.list():
                spec = pod.spec
                if spec is None or spec.stopped:
                    continue
                ready = [i for i in pod.instances() if str(i.status) in _READY_STATES]
                if len(ready) < spec.replicas:
                    pending.append(f"{app.name}/{pod.name} {len(ready)}/{spec.replicas}")
        return pending

    def __repr__(self) -> str:
        return f"Cluster({self.endpoints!r})"
