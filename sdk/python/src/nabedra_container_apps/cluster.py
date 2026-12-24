"""``Cluster``: the authenticated client for one cluster (plan: ``cluster.md`` "Cluster").

The constructor only validates its arguments; the first remote call opens the connection and
checks the cluster identity and the API version (``docs/api/v3.md`` §2). Closing the client never
stops anything in the cluster.
"""

from __future__ import annotations

import os
from functools import wraps
from types import TracebackType
from typing import Any, Callable, Literal, Sequence, TypeVar, cast, overload

from ._apps import AppCollection
from ._certificates import CertificateCollection
from ._common import check_flag, check_opaque_id, masked, newer_than_sdk, scrubbed
from ._deployment import Deployment, Preview
from ._jobs import JobCollection
from ._key import ApiKey
from ._links import LinkCollection
from ._machine_scale import MachineScaleCollection
from ._machines import MachineCollection
from ._quotas import QuotaCollection
from ._secrets import SecretCollection
from ._tokens import TokenCollection
from ._transport import Transport, parse_endpoint
from ._units import JSON, Timeout, invalid, parse_timeout
from ._updates import UpdateCollection
from ._usage import UsageCollection
from ._volumes import VolumeCollection
from ._webhooks import WebhookCollection
from .errors import ValidationError
from .events import Watch
from .specs import (
    _AWS_SETTING,
    App,
    Job,
    MachineScale,
    Updates,
    UsageWebhook,
    Webhook,
    _Fields,
    _Resource,
    _sequence,
)
from .status import ClusterResources, ClusterStatus, Metrics

__all__ = ["Cluster"]


_Declaration = App | Job | Webhook | UsageWebhook | MachineScale | Updates
_KINDS: dict[str, type[_Declaration]] = {
    "app": App, "job": Job, "webhook": Webhook, "usage_webhook": UsageWebhook, "machine_scale": MachineScale,
    "updates": Updates,
}
_EXPECTED = "must be an App, Job, Webhook, UsageWebhook, MachineScale or Updates"
_Method = TypeVar("_Method", bound=Callable[..., Any])


def _review_args(method: _Method) -> _Method:
    """Distinguish omitted keywords from explicitly passed defaults on a review commit."""
    @wraps(method)
    def checked(self: Cluster, *resources: _Declaration | Preview, **options: Any) -> Any:
        if resources and isinstance(resources[0], Preview) and (len(resources) != 1 or options):
            raise invalid("resources", "a preview must be passed alone without options")
        return method(self, *resources, **options)
    return cast(_Method, checked)


def _identity(resource: _Declaration, index: int, seen: set[tuple[str, str]]) -> str:
    for kind, cls in _KINDS.items():
        if isinstance(resource, cls):
            # The one declaration of a singleton kind has a fixed identity.
            if isinstance(resource, (UsageWebhook, MachineScale, Updates)):
                key = (kind, kind)
            else:
                key = (kind, resource.id)
            if key in seen:
                raise invalid(f"resources[{index}]", "duplicate resource")
            seen.add(key)
            return kind
    raise invalid(f"resources[{index}]", _EXPECTED)


def _new_in_126(entries: Sequence[JSON]) -> str | None:
    """The first declaration of a deploy that an ``nca`` before 1.2.6 cannot read, for a message."""
    for entry in entries:
        spec = entry["spec"]
        image = spec.get("image")
        listens = [*spec.get("on", ()), *spec.get("events", ())]
        if (
            spec.get("aws_role")
            or (isinstance(image, dict) and "builtin" in image)
            or any(name.startswith(_AWS_SETTING) for name in spec.get("env", ()))
            or "capacity.failed" in listens
            or (spec.get("infrastructure") and "machine.lost" in listens)
        ):
            return f"{entry['kind']} {spec['id']!r}"
    return None


@masked
class Cluster:
    """Authenticated client for one logical cluster: one endpoint and one ``nca_v1`` API key.

    ``endpoint``: ``https://host``, ``https://host:port``, ``host:port`` or ``host`` (bare host
    means port 7400; an ``https://`` URL without a port means 443). ``api_key``: the
    self-contained key from ``nca setup`` or ``tokens.create()``. ``timeout``: the deadline of each
    request attempt (a ``Duration`` or numeric seconds).

    Each collection is an attribute: ``apps``, ``machines``, ``machine_scale``, ``secrets``,
    ``certificates``, ``volumes``, ``jobs`` (with ``jobs.runs``), ``tokens``,
    ``usage``, ``quotas``, ``updates``, ``links`` and ``webhooks``. Use the client as a context
    manager, or call :meth:`close`; afterwards every call raises ``TransportError``.
    """

    apps: AppCollection
    machines: MachineCollection
    machine_scale: MachineScaleCollection
    secrets: SecretCollection
    certificates: CertificateCollection
    volumes: VolumeCollection
    jobs: JobCollection
    tokens: TokenCollection
    usage: UsageCollection
    quotas: QuotaCollection
    updates: UpdateCollection
    links: LinkCollection
    webhooks: WebhookCollection

    @scrubbed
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
        self.machine_scale = MachineScaleCollection(transport)
        self.secrets = SecretCollection(transport)
        self.certificates = CertificateCollection(transport)
        self.volumes = VolumeCollection(transport)
        self.jobs = JobCollection(transport)
        self.tokens = TokenCollection(transport)
        self.usage = UsageCollection(transport)
        self.quotas = QuotaCollection(transport)
        self.updates = UpdateCollection(transport)
        self.links = LinkCollection(transport)
        self.webhooks = WebhookCollection(transport)

    @classmethod
    @scrubbed
    def from_env(cls) -> Cluster:
        """The client configured by environment variables: ``Cluster(NCA_ENDPOINT, api_key=NCA_API_KEY)``. Raises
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
        """The authoritative cluster status and current cluster revision."""
        return ClusterStatus._from_wire(self._transport.request("GET", "/v3/cluster/status"))

    def resources(self) -> ClusterResources:
        """Capacity, allocatable, allocated and available resources summed over the machines
        that run workloads."""
        return ClusterResources._from_wire(self._transport.request("GET", "/v3/cluster/resources"))

    def metrics(self) -> Metrics:
        """Observed usage summed over every pod."""
        return Metrics._from_wire(self._transport.request("GET", "/v3/cluster/metrics"))

    @staticmethod
    def resources_from_dict(data: JSON) -> tuple[_Declaration, ...]:
        """Decode a resources document with validation paths rooted at resources[i]."""
        root = _Fields(data, "", ("resources",))
        items = _sequence(root.get("resources"), "resources", "resource objects")
        if not items:
            raise invalid("resources", "pass at least one resource")
        seen: set[tuple[str, str]] = set()
        result: list[_Declaration] = []
        for i, item in enumerate(items):
            path = f"resources[{i}]"
            fields = _Fields(item, path, ("kind", "spec"))
            kind = fields.get("kind")
            if not isinstance(kind, str) or kind not in _KINDS:
                raise invalid(f"{path}.kind", "must be app, job, webhook, usage_webhook, machine_scale or updates")
            if not isinstance(fields.get("spec"), dict):
                raise invalid(f"{path}.spec", "must be an object")
            resource = _KINDS[kind]._read(fields.get("spec"), path)
            _identity(resource, i, seen)
            result.append(fields.build(path, lambda: resource))
        return root.build("", lambda: tuple(result))

    @overload
    def deploy(self, preview: Preview, /) -> Deployment: ...

    @overload
    def deploy(self, *resources: _Declaration, refresh_images: bool = False,
               dry_run: Literal[False] = False, adopt: Sequence[str] | None = None) -> Deployment: ...

    @overload
    def deploy(self, *resources: _Declaration, refresh_images: bool = False,
               dry_run: Literal[True], adopt: Sequence[str] | None = None) -> Preview: ...

    @overload
    def deploy(self, *resources: _Declaration, refresh_images: bool = False,
               dry_run: bool, adopt: Sequence[str] | None = None) -> Deployment | Preview: ...

    @scrubbed
    @_review_args
    def deploy(
        self,
        *resources: _Declaration | Preview,
        refresh_images: bool = False,
        dry_run: bool = False,
        adopt: Sequence[str] | None = None,
    ) -> Deployment | Preview:
        """Atomically replace supplied declarations, preview them, or commit a reviewed Preview."""
        if not resources:
            raise invalid("resources", "pass at least one resource")
        if isinstance(resources[0], Preview):
            if len(resources) != 1 or refresh_images is not False or dry_run is not False or adopt is not None:
                raise invalid("resources", "a reviewed preview must be committed alone without overrides")
            body = resources[0]._commit()
        else:
            seen: set[tuple[str, str]] = set()
            entries = []
            for i, resource in enumerate(resources):
                if not isinstance(resource, _Resource):
                    raise invalid(f"resources[{i}]", _EXPECTED)
                kind = _identity(resource, i, seen)
                if resource._left_out:  # a deploy replaces the whole declaration, so they would be lost
                    what = f"{kind} {getattr(resource, 'id', kind)!r}"
                    found = f"{', '.join(resource._left_out)}: unknown field, which this deploy would remove"
                    raise invalid(f"resources[{i}].{resource._left_out[0]}", newer_than_sdk(what, found))
                entries.append({"kind": kind, "spec": resource.to_dict()})
            body = {
                "resources": entries,
                "refresh_images": check_flag(refresh_images, "refresh_images"),
                "dry_run": check_flag(dry_run, "dry_run"),
                "adopt": [],
            }
            for i, volume_id in enumerate(_sequence(adopt, "adopt", "retained volume IDs")):
                check_opaque_id(volume_id, f"adopt[{i}]")
                if volume_id in body["adopt"]:
                    raise invalid(f"adopt[{i}]", "duplicate volume ID")
                body["adopt"].append(volume_id)

        redact = [value for entry in body["resources"] for field in ("files", "env")
                  for value in entry["spec"].get(field, {}).values() if isinstance(value, str)]
        if "review_token" in body:
            redact.append(body["review_token"])
        try:
            data = self._transport.request("POST", "/v3/deploy", body, write="repeatable", redact=redact)
        except ValidationError:
            newer = _new_in_126(body["resources"])
            older = self._transport.older_than((1, 2, 6), newer) if newer else None
            if older is None:
                raise
            raise older from None
        if dry_run:
            return Preview._from_wire(data, body)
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
