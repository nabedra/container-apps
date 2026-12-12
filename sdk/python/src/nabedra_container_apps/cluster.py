"""``Cluster``: the authenticated client for one cluster (plan: ``cluster.md`` "Cluster").

The constructor only validates its arguments; the first remote call opens the connection and
checks the cluster identity and the API version (``docs/api/v2.md`` §2). Closing the client never
stops anything in the cluster.
"""

from __future__ import annotations

import os
from types import TracebackType
from typing import Sequence

from ._apps import AppCollection
from ._common import check_flag
from ._connections import ConnectionCollection
from ._crons import CronCollection
from ._deployment import Deployment
from ._images import ImageCollection
from ._key import ApiKey
from ._machines import MachineCollection
from ._prices import PriceCollection
from ._registries import RegistryCollection
from ._secrets import SecretCollection
from ._tokens import TokenCollection
from ._transport import QueryValue, Transport, parse_endpoint
from ._units import Timeout, invalid, parse_timeout
from ._usage import UsageCollection
from ._volumes import VolumeCollection
from ._webhooks import WebhookCollection
from .errors import ValidationError
from .events import Watch
from .specs import App
from .status import ClusterResources, ClusterStatus, Metrics

__all__ = ["Cluster"]


class Cluster:
    """Authenticated client for one logical cluster: one endpoint and one ``nca_v1`` API key.

    ``endpoint``: ``https://host``, ``https://host:port``, ``host:port`` or ``host`` (bare host
    means port 7400; an ``https://`` URL without a port means 443). ``api_key``: the
    self-contained key from ``nca init`` or ``tokens.create()``. ``timeout``: the deadline of each
    request attempt (a ``Duration`` or numeric seconds).

    Each collection is an attribute: ``apps``, ``machines``, ``secrets``, ``registries``,
    ``images``, ``connections``, ``volumes``, ``crons`` (with ``crons.runs``), ``tokens``,
    ``usage``, ``prices`` and ``webhooks``. Use the client as a context manager, or call
    :meth:`close`; afterwards every call raises ``TransportError``.
    """

    apps: AppCollection
    machines: MachineCollection
    secrets: SecretCollection
    registries: RegistryCollection
    images: ImageCollection
    connections: ConnectionCollection
    volumes: VolumeCollection
    crons: CronCollection
    tokens: TokenCollection
    usage: UsageCollection
    prices: PriceCollection
    webhooks: WebhookCollection

    def __init__(self, endpoint: str, *, api_key: str, timeout: Timeout = "30s") -> None:
        parse_endpoint(endpoint)
        key = ApiKey.parse(api_key)
        seconds = parse_timeout(timeout, path="timeout")
        if seconds is None:
            raise ValidationError("timeout: must be a duration or a positive number of seconds", path="timeout")
        # The one transport of this client. Collections and cluster-level calls send every
        # request through it (see ``_transport`` for its interface).
        self._transport = Transport(endpoint, key, seconds)

        transport = self._transport
        self.apps = AppCollection(transport)
        self.machines = MachineCollection(transport)
        self.secrets = SecretCollection(transport)
        self.registries = RegistryCollection(transport)
        self.images = ImageCollection(transport)
        self.connections = ConnectionCollection(transport)
        self.volumes = VolumeCollection(transport)
        self.crons = CronCollection(transport)
        self.tokens = TokenCollection(transport)
        self.usage = UsageCollection(transport)
        self.prices = PriceCollection(transport)
        self.webhooks = WebhookCollection(transport)

    @classmethod
    def from_env(cls) -> Cluster:
        """The client of a handler pod: ``Cluster(NCA_ENDPOINT, api_key=NCA_API_KEY)``. Raises
        ``ValidationError`` naming a missing or empty variable (never its value)."""
        values: dict[str, str] = {}
        for name in ("NCA_ENDPOINT", "NCA_API_KEY"):
            value = os.environ.get(name)
            if value is None or not value.strip():
                raise ValidationError(f"{name} is not set", path=name)
            values[name] = value
        return cls(values["NCA_ENDPOINT"], api_key=values["NCA_API_KEY"])

    @property
    def endpoint(self) -> str:
        """The normalized HTTPS origin ``https://host:port``."""
        return self._transport.endpoint

    # ── cluster-level calls ─────────────────────────────────────────────────────────────────

    def status(self) -> ClusterStatus:
        """The authoritative cluster status, including the cluster ``revision`` to pass as
        ``expected_revision``."""
        return ClusterStatus._from_wire(self._transport.request("GET", "/v2/cluster/status"))

    def resources(self) -> ClusterResources:
        """Capacity, allocatable, allocated and available resources summed over the machines
        that run workloads."""
        return ClusterResources._from_wire(self._transport.request("GET", "/v2/cluster/resources"))

    def metrics(self) -> Metrics:
        """Observed usage summed over every pod."""
        return Metrics._from_wire(self._transport.request("GET", "/v2/cluster/metrics"))

    def deploy(
        self,
        *apps: App,
        refresh_images: bool = False,
        expected_revision: int | None = None,
    ) -> Deployment:
        """Creates or updates every app passed, in one atomic commit (all or none), and returns
        once committed.

        Upsert only: apps not passed are left untouched; delete with ``apps.remove()``. The order
        of the apps does not matter; the same app ID twice is refused (``ValidationError`` at
        ``apps[i].id``). ``refresh_images=True`` re-resolves image tags; ``expected_revision``
        makes the call fail with ``ConflictError`` if the cluster revision changed since you read
        it. Use ``Deployment.wait_ready()`` to wait for the rollout of every passed app.
        """
        if not apps:
            raise invalid("apps", "pass at least one App")
        seen: set[str] = set()
        for index, app in enumerate(apps):
            if not isinstance(app, App):
                raise invalid(f"apps[{index}]", "must be an App")
            if app.id in seen:
                raise invalid(f"apps[{index}].id", f"the app {app.id!r} is passed more than once")
            seen.add(app.id)
        query: list[tuple[str, QueryValue]] = []
        if check_flag(refresh_images, "refresh_images"):
            query.append(("refresh_images", True))
        data = self._transport.request(
            "POST",
            "/v2/apps:deploy",
            {"apps": [app.to_dict() for app in apps]},
            query=query,
            write="repeatable",
            if_match=expected_revision,
        )
        return Deployment._from_wire(data, self._transport)

    def watch(self, *, events: Sequence[str] | None = None, cursor: int | None = None) -> Watch:
        """The committed event stream: event types or ``"prefix.*"`` patterns (``None``: all),
        after ``cursor`` (``None``: from now). See :class:`Watch`."""
        types, start = Watch._check_args(events, cursor)
        self._transport._check_usable()
        return Watch(self._transport, types, start)

    # ── lifecycle ───────────────────────────────────────────────────────────────────────────

    def close(self) -> None:
        """Closes connections and streams; idempotent. Later calls raise ``TransportError``.
        Rollouts in the cluster continue."""
        self._transport.close()

    def __enter__(self) -> Cluster:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"Cluster({self.endpoint!r})"
