"""The SDK's exception hierarchy (plan: ``cluster.md`` "Errors"; wire: ``docs/api/v3.md`` §5).


Every instance carries ``code`` (the wire code, or an SDK code for errors the SDK raises on its
own), ``message``, ``request_id`` (the ``X-Request-Id`` of the answer, if one arrived), ``status``
(the HTTP status, if one arrived) and ``path`` (the field path of a declaration error, if any).
Messages never contain API keys, token values or secret payloads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

if TYPE_CHECKING:
    from .status import AppStatus

__all__ = [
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


class ContainerAppsError(Exception):
    """Base class of every error the SDK raises."""

    code: str = "error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        request_id: str | None = None,
        status: int | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message: str = message
        if code is not None:
            self.code = code
        self.request_id: str | None = request_id
        self.status: int | None = status
        self.path: str | None = path

    def __str__(self) -> str:
        suffix = f" (request {self.request_id})" if self.request_id else ""
        return f"{self.code}: {self.message}{suffix}"

    def __repr__(self) -> str:
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r}, request_id={self.request_id!r})"

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, (type(self), self.message, self.code, self.request_id, self.status, self.path))


def _rebuild(
    cls: type[ContainerAppsError],
    message: str,
    code: str,
    request_id: str | None,
    status: int | None,
    path: str | None,
) -> ContainerAppsError:
    return cls(message, code=code, request_id=request_id, status=status, path=path)


class ValidationError(ContainerAppsError):
    """``invalid``: a malformed or invalid request or declaration, found locally or by the daemon."""

    code = "invalid"


class AuthenticationError(ContainerAppsError):
    """``unauthenticated``: missing, malformed, revoked, expired or foreign key, or the endpoint
    belongs to another cluster than the key."""

    code = "unauthenticated"


class ForbiddenError(ContainerAppsError):
    """``forbidden``: the key's scope does not allow the call."""

    code = "forbidden"


class NotFoundError(ContainerAppsError):
    """``not_found``: the resource is absent."""

    code = "not_found"


class ConflictError(ContainerAppsError):
    """``conflict``: stale ``if_version``, ownership or uniqueness collision, a reference
    that prevents removal, or a state that forbids the action."""

    code = "conflict"


class UnavailableError(ContainerAppsError):
    """``unavailable``: no quorum or leader, a feature this cluster does not ship, or a daemon that
    is not initialised. A write that ends with this error was never proposed."""

    code = "unavailable"


class TransportError(ContainerAppsError):
    """TLS, networking, a redirect, a malformed answer or a closed client. Nothing happened, or a
    repeatable write may have happened (calling it again is safe)."""

    code = "transport"


class UnknownOutcomeError(ContainerAppsError):
    """A non-repeatable write may or may not have happened; check before repeating it."""

    code = "unknown_outcome"


class WaitTimeoutError(ContainerAppsError, TimeoutError):
    """The caller's run or drain wait expired."""

    code = "timeout"


class DeploymentError(ContainerAppsError):
    """A failed, superseded or stopped rollout, or a caller's wait timeout."""

    code = "deployment"

    def __init__(self, message: str, state: str, deployment_id: str, targets: tuple[AppStatus, ...]) -> None:
        super().__init__(message)
        self.state = state
        self.deployment_id = deployment_id
        self.targets = targets

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.message, self.state, self.deployment_id, self.targets))


class CursorExpiredError(ContainerAppsError):
    """``cursor_expired``: the event cursor is older than the retained event log."""

    code = "cursor_expired"


def _malformed_answer(
    message: str, *, path: str | None = None, request_id: str | None = None, status: int | None = None
) -> TransportError:
    """The error for a well-delivered answer whose content does not have the documented shape
    (a body or stream line that is not JSON, a missing field, a wrong type, a server declaration
    ``from_dict`` refuses): a :class:`TransportError` with code ``invalid_response``. It is never
    a :class:`ValidationError`, which would blame the caller, nor the bare base class. Every
    malformed answer in the package goes through here. Private to the package."""
    return TransportError(message, code="invalid_response", path=path, request_id=request_id, status=status)


# Wire code -> class (admin API v3). ``internal`` and unknown codes raise ``ContainerAppsError``
# itself; ``incompatible_api`` is an ``UnavailableError`` (admin API v3) and the transport also
# makes the client unusable after it.
_BY_CODE: Mapping[str, type[ContainerAppsError]] = {
    "invalid": ValidationError,
    "unauthenticated": AuthenticationError,
    "forbidden": ForbiddenError,
    "not_found": NotFoundError,
    "conflict": ConflictError,
    "unavailable": UnavailableError,
    "incompatible_api": UnavailableError,
    "unknown_outcome": UnknownOutcomeError,
    "cursor_expired": CursorExpiredError,
}

# The codes the wire contract defines (v2.md §5, kept by v3.md). They are not the peer's free text,
# so ``Transport.mask_error`` keeps them as received and every decision on a code sees the real one.
_WIRE_CODES: frozenset[str] = frozenset({*_BY_CODE, "internal"})


def error_from_wire(status: int | None, body: Any, *, request_id: str | None = None) -> ContainerAppsError:
    """The exception for an error answer.

    ``body`` is the decoded JSON of the answer (or of an ``{"error": ...}`` stream line), or
    ``None`` when it was empty or not JSON. ``request_id`` is the ``X-Request-Id`` header; the
    envelope's ``request_id`` wins when present. A body that is not the §5 envelope, or a code
    the SDK does not know, gives ``ContainerAppsError`` itself with code ``http_<status>`` (or
    the unknown code). Private to the package.
    """
    code: str | None = None
    message = ""
    path: str | None = None
    envelope = body.get("error") if isinstance(body, dict) else None
    if isinstance(envelope, dict):
        raw_code = envelope.get("code")
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
        raw_message = envelope.get("message")
        if isinstance(raw_message, str):
            message = raw_message
        raw_rid = envelope.get("request_id")
        if isinstance(raw_rid, str) and raw_rid:
            request_id = raw_rid
        raw_path = envelope.get("path")
        if isinstance(raw_path, str) and raw_path:
            path = raw_path
    if not message:
        message = f"HTTP {status}" if status is not None else "error"
    if code is None:
        code = f"http_{status}" if status is not None else "error"
    cls = _BY_CODE.get(code, ContainerAppsError)
    return cls(message, code=code, request_id=request_id, status=status, path=path)
