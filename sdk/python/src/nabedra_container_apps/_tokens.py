"""``cluster.tokens`` and the two-step issuance shared with ``machines.invite`` (plan:
``cluster/tokens.md``; wire: ``docs/api/v2.md`` §6.1, §11.6)."""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from typing import Any, get_args

from ._common import OPAQUE_ID as _OPAQUE_ID, check_opaque_id, duration_ms, items_of, malformed
from ._transport import Transport, seg
from ._units import Duration, invalid
from .specs import _check_labels
from .status import Token, TokenScope

__all__ = ["TokenCollection", "issue"]

_JOIN_SCOPES = ("join-as-worker", "join-as-controller")


def issue(transport: Transport, path: str, body: Mapping[str, Any]) -> Token:
    """Creates an inactive token with ``POST path``, then confirms it with
    ``POST /v2/tokens/{id}:confirm`` and returns it with its one-time value.

    Both requests are repeatable writes: a lost answer is retried with the same idempotency key,
    so the daemon returns the token it already minted instead of minting a second one. A token
    whose confirmation never succeeds stays inactive and is deleted by the cluster after
    5 minutes; the error raised here never contains its value.
    """
    data = transport.request("POST", path, dict(body), write="repeatable")
    token = Token._from_wire(data)
    if token.value is None:
        raise malformed("Token", "the cluster issued a token without its value", "value")
    if _OPAQUE_ID.fullmatch(token.id) is None:
        # A server-sent ID, so a malformed answer, never a ValidationError of the caller.
        raise malformed("Token", "id is not an ID issued by the cluster", "id")
    secrets = [token.value] + ([token.bootstrap] if token.bootstrap else [])
    transport.request("POST", f"/v2/tokens/{seg(token.id)}:confirm", {}, write="repeatable", redact=secrets)
    return token


class TokenCollection:
    """``cluster.tokens``: API keys and join tokens. Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"TokenCollection({self._transport.endpoint!r})"

    def create(
        self,
        *,
        scope: TokenScope,
        expires_in: Duration | None = None,
        max_uses: int | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> Token:
        """Issues a credential and returns it with its one-time ``value``.

        ``admin``, ``read`` and ``infrastructure`` give an ``nca_v1`` API key (no expiry unless
        ``expires_in`` is set; ``max_uses`` must stay ``None``). ``join-as-worker`` and
        ``join-as-controller`` give a join token that defaults to 15 minutes and one use, with a
        ``bootstrap`` script; ``labels`` apply to ``join-as-worker`` only. The token becomes
        usable only after the SDK confirms it received the value, so calling again after a
        ``TransportError`` is safe and leaves nothing to clean up.
        """
        if scope not in get_args(TokenScope):
            raise invalid("scope", "must be one of " + ", ".join(get_args(TokenScope)))
        if max_uses is not None:
            if scope not in _JOIN_SCOPES:
                raise invalid("max_uses", "applies to join-as-worker and join-as-controller tokens only")
            if not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses < 1:
                raise invalid("max_uses", "must be a positive integer or None")
        label_map: dict[str, str] | None = None
        if labels is not None:
            label_map = _check_labels(labels, "labels")
            if label_map and scope != "join-as-worker":
                raise invalid("labels", "apply to join-as-worker tokens only")
        body: dict[str, Any] = {
            "scope": scope,
            "expires_in": None if expires_in is None else duration_ms(expires_in, "expires_in"),
            "max_uses": max_uses,
            "labels": label_map,
        }
        return issue(self._transport, "/v2/tokens", body)

    def list(self) -> builtins.list[Token]:
        """Metadata of every active token (``value`` and ``bootstrap`` are ``None``)."""
        items = self._transport.paginate("/v2/tokens")
        return items_of(items, lambda item, path: Token._from_wire(item, path=path))

    def revoke(self, token_id: str) -> None:
        """Revokes the token (idempotent). Hosts that already joined with it stay enrolled."""
        self._transport.request("DELETE", f"/v2/tokens/{seg(check_opaque_id(token_id, 'token_id'))}", write="repeatable")
