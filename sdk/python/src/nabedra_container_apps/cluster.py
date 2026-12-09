"""``Cluster``: the authenticated client for one cluster (plan: ``cluster.md`` "Cluster").

The constructor only validates its arguments; the first remote call opens the connection and
checks the cluster identity and the API version (``docs/api/v2.md`` §2). Closing the client never
stops anything in the cluster.
"""

from __future__ import annotations

import os
from types import TracebackType
from typing import Sequence

from ._key import ApiKey
from ._transport import Transport, parse_endpoint
from ._units import Timeout, parse_timeout
from .errors import ValidationError
from .events import Watch

__all__ = ["Cluster"]


class Cluster:
    """Authenticated client for one logical cluster: one endpoint and one ``nca_v1`` API key.

    ``endpoint``: ``https://host``, ``https://host:port``, ``host:port`` or ``host`` (bare host
    means port 7400; an ``https://`` URL without a port means 443). ``api_key``: the
    self-contained key from ``nca init`` or ``tokens.create()``. ``timeout``: the deadline of each
    request attempt (a ``Duration`` or numeric seconds).
    """

    def __init__(self, endpoint: str, *, api_key: str, timeout: Timeout = "30s") -> None:
        parse_endpoint(endpoint)
        key = ApiKey.parse(api_key)
        seconds = parse_timeout(timeout, path="timeout")
        if seconds is None:
            raise ValidationError("timeout: must be a duration or a positive number of seconds", path="timeout")
        # The one transport of this client. Collections and cluster-level calls send every
        # request through it (see ``_transport`` for its interface).
        self._transport = Transport(endpoint, key, seconds)

        # ── collections (attached by the collections package; edit only this block) ──────────
        # self.apps = AppCollection(self._transport)
        # self.machines = ...
        # ─────────────────────────────────────────────────────────────────────────────────────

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

    # ── cluster-level calls (status, resources, metrics, deploy: collections package) ────────

    def watch(self, *, events: Sequence[str] | None = None, cursor: int | None = None) -> Watch:
        """The committed event stream: event types or ``"prefix.*"`` patterns (``None``: all),
        after ``cursor`` (``None``: from now). See :class:`Watch`."""
        types, start = Watch._check_args(events, cursor)
        self._transport._check_usable()
        return Watch(self._transport, types, start)

    # ── lifecycle ───────────────────────────────────────────────────────────────────────────

    def close(self) -> None:
        """Closes connections and streams; idempotent. Later calls raise ``TransportError``."""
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
