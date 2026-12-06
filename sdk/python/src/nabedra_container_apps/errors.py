"""The SDK's exception hierarchy. Plan: SDK reference ("errors"), Contracts ("Errors").

Every error the admin API returns is ``{"error": {"code", "message", "request_id"}}``. Each
code maps to exactly one exception class; connection failures are :class:`TransportError`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Type

__all__ = [
    "ContainerAppsError",
    "AuthenticationError",
    "ForbiddenError",
    "NotFoundError",
    "ConflictError",
    "ValidationError",
    "UnavailableError",
    "UnknownOutcomeError",
    "TransportError",
]


class ContainerAppsError(Exception):
    """Base class of every error raised by the SDK."""

    code: str = "error"

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
        status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.request_id = request_id
        self.status = status

    def __str__(self) -> str:
        suffix = f" (request {self.request_id})" if self.request_id else ""
        return f"{self.code}: {self.message}{suffix}"


class AuthenticationError(ContainerAppsError):
    """``unauthenticated``: no token, an unknown, expired or revoked token."""

    code = "unauthenticated"


class ForbiddenError(ContainerAppsError):
    """``forbidden``: the token's role does not allow the call."""

    code = "forbidden"


class NotFoundError(ContainerAppsError):
    """``not_found``: the resource does not exist, or a watch cursor is older than the kept log."""

    code = "not_found"


class ConflictError(ContainerAppsError):
    """``conflict``: ``expected_revision`` or a generation moved, or the name is taken."""

    code = "conflict"


class ValidationError(ContainerAppsError):
    """``invalid``: the request or spec is malformed. Raised client-side by ``validate()`` too."""

    code = "invalid"

    def __init__(self, message: str, *, errors: Optional[List[str]] = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.errors: List[str] = list(errors) if errors else [message]


class UnavailableError(ContainerAppsError):
    """``unavailable``: no leader right now, a local fault, or a feature this cluster does not ship."""

    code = "unavailable"


class UnknownOutcomeError(ContainerAppsError):
    """``unknown_outcome``: a write may or may not have committed.

    Retrying the same call is safe: the SDK sends an ``Idempotency-Key`` on every write and
    the server returns the stored response for a repeated key. ``idempotency_key`` holds it.
    """

    code = "unknown_outcome"

    def __init__(self, message: str, *, idempotency_key: Optional[str] = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.idempotency_key = idempotency_key


class TransportError(ContainerAppsError):
    """No endpoint could be reached, TLS failed, or the answer was not valid HTTP/JSON."""

    code = "transport"


_BY_CODE: Dict[str, Type[ContainerAppsError]] = {
    "unauthenticated": AuthenticationError,
    "forbidden": ForbiddenError,
    "not_found": NotFoundError,
    "conflict": ConflictError,
    "invalid": ValidationError,
    "unavailable": UnavailableError,
    "unknown_outcome": UnknownOutcomeError,
}

_BY_STATUS: Dict[int, str] = {
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    400: "invalid",
    503: "unavailable",
    504: "unknown_outcome",
}


def error_from_response(status: int, body: Any) -> ContainerAppsError:
    """Builds the exception for an error answer (``body`` is the decoded JSON, if any)."""
    code: Optional[str] = None
    message = ""
    request_id: Optional[str] = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code") if isinstance(err.get("code"), str) else None
        message = str(err.get("message", ""))
        rid = err.get("request_id")
        request_id = str(rid) if rid is not None else None
    if code is None:
        code = _BY_STATUS.get(status)
    if not message:
        message = f"HTTP {status}"
    cls = _BY_CODE.get(code or "", ContainerAppsError)
    return cls(message, code=code or f"http_{status}", request_id=request_id, status=status)
