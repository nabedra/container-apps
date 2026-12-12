"""Nabedra Container Apps Python SDK (1.1.0).

Declares apps and administers a cluster through the admin API v2 over HTTPS with one endpoint
and one ``nca_v1`` API key. Standard library only; importing it does no I/O.
"""

from . import webhook
from ._units import JSON, Duration, JSONValue, Size, Timeout
from ._version import __version__
from .cluster import Cluster
from .errors import (
    AuthenticationError,
    ConflictError,
    ContainerAppsError,
    CursorExpiredError,
    DeploymentFailedError,
    DeploymentStoppedError,
    ForbiddenError,
    NotFoundError,
    SupersededError,
    TimeoutError,
    TransportError,
    UnavailableError,
    UnknownOutcomeError,
    ValidationError,
)
from .events import Event, Watch

__all__ = [
    "__version__",
    # client and events
    "Cluster",
    "Watch",
    "Event",
    "webhook",
    # type aliases
    "Duration",
    "Timeout",
    "Size",
    "JSONValue",
    "JSON",
    # errors
    "ContainerAppsError",
    "ValidationError",
    "AuthenticationError",
    "ForbiddenError",
    "NotFoundError",
    "ConflictError",
    "UnavailableError",
    "TransportError",
    "UnknownOutcomeError",
    "TimeoutError",
    "DeploymentFailedError",
    "SupersededError",
    "DeploymentStoppedError",
    "CursorExpiredError",
]

# ── specs and results (P14a; edit only this block) ─────────────────────────────────────────
from .specs import (  # noqa: E402
    App,
    Autoscale,
    Connection,
    Cron,
    Handler,
    Metric,
    PodSpec,
    Price,
    PriceSheet,
    Route,
    Secret,
    Volume,
    Webhook,
)
from .status import (  # noqa: E402
    AppStatus,
    Change,
    CheckResult,
    ClusterResources,
    ClusterStatus,
    CostRow,
    CronRun,
    Delivery,
    DeploymentAction,
    DeploymentState,
    DeploymentStatus,
    Log,
    Machine,
    MachineState,
    Metrics,
    Pod,
    PodState,
    Quantity,
    RegistryInfo,
    Revision,
    RunState,
    SecretInfo,
    Token,
    TokenScope,
    UsageRow,
    VolumeStatus,
)

__all__ += [
    # declarations
    "App",
    "PodSpec",
    "Autoscale",
    "Metric",
    "Route",
    "Handler",
    "Volume",
    "Connection",
    "Cron",
    "Webhook",
    "Secret",
    "PriceSheet",
    "Price",
    # results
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
    # literal types of results
    "PodState",
    "MachineState",
    "RunState",
    "DeploymentAction",
    "DeploymentState",
    "TokenScope",
]
# ── end of specs and results ───────────────────────────────────────────────────────────────

# ── deployments and collections (P14b) ─────────────────────────────────────────────────────
from ._apps import AppCollection  # noqa: E402
from ._connections import ConnectionCollection  # noqa: E402
from ._crons import CronCollection, CronRunCollection  # noqa: E402
from ._deployment import Deployment  # noqa: E402
from ._images import ImageCollection  # noqa: E402
from ._machines import MachineCollection  # noqa: E402
from ._prices import PriceCollection  # noqa: E402
from ._registries import RegistryCollection  # noqa: E402
from ._secrets import SecretCollection  # noqa: E402
from ._tokens import TokenCollection  # noqa: E402
from ._usage import UsageCollection  # noqa: E402
from ._volumes import VolumeCollection  # noqa: E402
from ._webhooks import WebhookCollection  # noqa: E402

__all__ += [
    "Deployment",
    # collections (obtained from Cluster, named for type annotations)
    "AppCollection",
    "MachineCollection",
    "SecretCollection",
    "RegistryCollection",
    "ImageCollection",
    "ConnectionCollection",
    "VolumeCollection",
    "CronCollection",
    "CronRunCollection",
    "TokenCollection",
    "UsageCollection",
    "PriceCollection",
    "WebhookCollection",
]
# ── end of deployments and collections ─────────────────────────────────────────────────────
