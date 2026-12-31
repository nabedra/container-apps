"""Nabedra Container Apps Python SDK (1.3.2).

Declares apps and administers a cluster through the admin API v3 over HTTPS with one endpoint
and one ``nca_v1`` API key. Standard library only; importing it does no I/O.
"""

from . import aws, webhook
from ._units import JSON, Duration, JSONValue, Size, Timeout
from ._version import __version__
from .cluster import Cluster
from .errors import (
    AuthenticationError,
    ConflictError,
    ContainerAppsError,
    CursorExpiredError,
    DeploymentError,
    ForbiddenError,
    NotFoundError,
    WaitTimeoutError,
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
    "aws",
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
    "WaitTimeoutError",
    "DeploymentError",
    "CursorExpiredError",
]

from .specs import (  # noqa: E402
    App,
    Autoscale,
    Job,
    Login,
    MachineScale,
    Metric,
    PrivateImage,
    Rollout,
    Route,
    Sandboxes,
    Secret,
    Updates,
    UsageWebhook,
    Volume,
    Webhook,
)
from .status import (  # noqa: E402
    AppStatus,
    Certificate,
    Change,
    CheckResult,
    ClusterResources,
    ClusterStatus,
    JobRun,
    Delivery,
    DeploymentAction,
    DeploymentState,
    DeploymentStatus,
    Held,
    Link,
    Log,
    Machine,
    MachineScaleStatus,
    MachineState,
    MachineUpdate,
    Metrics,
    Pod,
    PodState,
    Quantity,
    Quota,
    Revision,
    RolloutState,
    RolloutStatus,
    RolloutVersion,
    RouteCertificate,
    RunState,
    SecretInfo,
    Source,
    Token,
    TokenScope,
    UpdateCheck,
    UpdateStatus,
    UsageBatch,
    UsageRecord,
    UsageRow,
    UsageStatus,
    VolumeStatus,
    ZoneSpread,
)

__all__ += [
    # declarations
    "App",
    "Autoscale",
    "Metric",
    "Route",
    "Rollout",
    "Volume",
    "Job",
    "Webhook",
    "Secret",
    "PrivateImage",
    "Login",
    "UsageWebhook",
    "MachineScale",
    "Sandboxes",
    "Updates",
    # results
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
    "Delivery",
    "SecretInfo",
    "Source",
    "MachineScaleStatus",
    "ZoneSpread",
    "UpdateStatus",
    "UpdateCheck",
    "MachineUpdate",
    "Link",
    "Certificate",
    "RouteCertificate",
    "Token",
    "UsageRow",
    "UsageBatch",
    "UsageRecord",
    "UsageStatus",
    "Held",
    "Quota",
    "Revision",
    "Change",
    "DeploymentStatus",
    # literal types of results
    "PodState",
    "MachineState",
    "RunState",
    "DeploymentAction",
    "DeploymentState",
    "RolloutState",
    "TokenScope",
]

from ._apps import AppCollection  # noqa: E402
from ._common import LogStream  # noqa: E402
from ._certificates import CertificateCollection  # noqa: E402
from ._jobs import JobCollection, JobRunCollection  # noqa: E402
from ._links import LinkCollection  # noqa: E402
from ._deployment import Deployment, Preview  # noqa: E402
from ._machine_scale import MachineScaleCollection  # noqa: E402
from ._machines import MachineCollection  # noqa: E402
from ._quotas import QuotaCollection  # noqa: E402
from ._commands import Command, CommandCollection, CommandOutput, CommandResult, CommandStream, Shell  # noqa: E402
from ._forward import Browser, Forward, Screen  # noqa: E402
from ._sandbox_files import SandboxFile, SandboxFiles  # noqa: E402
from ._sandboxes import Sandbox, SandboxCollection, SandboxSnapshot, SnapshotCollection  # noqa: E402
from ._secrets import SecretCollection  # noqa: E402
from ._tokens import TokenCollection  # noqa: E402
from ._updates import UpdateCollection  # noqa: E402
from ._usage import UsageCollection  # noqa: E402
from ._volumes import VolumeCollection  # noqa: E402
from ._webhooks import WebhookCollection  # noqa: E402

__all__ += [
    "Deployment",
    "Preview",
    "LogStream",
    # collections (obtained from Cluster, named for type annotations)
    "AppCollection",
    "MachineCollection",
    "MachineScaleCollection",
    "SecretCollection",
    "CertificateCollection",
    "VolumeCollection",
    "JobCollection",
    "JobRunCollection",
    "TokenCollection",
    "UsageCollection",
    "QuotaCollection",
    "SandboxCollection",
    "Sandbox",
    "SandboxSnapshot",
    "SnapshotCollection",
    "SandboxFiles",
    "SandboxFile",
    "CommandCollection",
    "Command",
    "CommandOutput",
    "CommandResult",
    "CommandStream",
    "Shell",
    "Browser",
    "Forward",
    "Screen",
    "UpdateCollection",
    "LinkCollection",
    "WebhookCollection",
]
