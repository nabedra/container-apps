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
