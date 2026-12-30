"""``cluster.tokens`` and the two-step issuance shared with ``machines.invite`` (plan:
``cluster/tokens.md``; wire: ``docs/api/v3.md``)."""

from __future__ import annotations

import builtins
from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from ._common import OPAQUE_ID as _OPAQUE_ID, check_opaque_id, duration_ms, items_of, malformed, masked, scrubbed
from ._transport import Transport, seg
from ._units import Duration, invalid
from .specs import _check_dns_label, _check_labels, _sequence
from .status import Token, TokenScope

__all__ = ["TokenCollection", "issue"]

_JOIN_SCOPES = ("join-as-worker", "join-as-controller", "join-auto")


def issue(transport: Transport, path: str, body: Mapping[str, Any]) -> Token:
    """Creates an inactive token with ``POST path``, then confirms it with
    ``POST /v3/tokens/{id}:confirm`` and returns it with its one-time value.

    Both requests are repeatable writes: a lost answer is retried with the same idempotency key,
    so the daemon returns the token it already minted instead of minting a second one. A token
    whose confirmation never succeeds stays inactive and is deleted by the cluster after
    5 minutes; the error raised here never contains its value or a part of it (``Transport.mask``).
    The public calls that issue a token are ``scrubbed``, so the frames of this function in the
    traceback of that error keep no local variable either.
    """
    data = transport.request("POST", path, dict(body), write="repeatable")
    token = Token._from_wire(data)
    if not token.value:
        raise malformed("Token", "the cluster issued a token without its value", "value")
    if _OPAQUE_ID.fullmatch(token.id) is None:
        # A server-sent ID, so a malformed answer, never a ValidationError of the caller.
        raise malformed("Token", "id is not an ID issued by the cluster", "id")
    secrets = [token.value] + ([token.bootstrap] if token.bootstrap else [])
    transport.request("POST", f"/v3/tokens/{seg(token.id)}:confirm", {}, write="repeatable", redact=secrets)
    return token


@masked
class TokenCollection:
    """``cluster.tokens``: API keys and join tokens. Obtained from ``Cluster``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def __repr__(self) -> str:
        return f"TokenCollection({self._transport.endpoint!r})"

    @scrubbed
    def create(
        self,
        *,
        scope: Literal["admin", "read", "infrastructure", "deploy", "billing", "sandbox"],
        expires_in: Duration | None = None,
        workloads: Sequence[str] | None = None,
        labels: Mapping[str, str] | None = None,
        secrets: Sequence[str] | None = None,
        connects_to: Sequence[str] | None = None,
    ) -> Token:
        """Issue an API key. A deploy key requires an explicit app/id or job/id allowlist. A
        billing key, for a usage receiver, may call the quota routes, ``usage.get``,
        ``apps.list``, ``apps.stop`` and ``apps.start``, and nothing else. A sandbox key requires
        at least one label and can use only the secrets and apps named here."""
        if scope not in get_args(TokenScope) or scope in _JOIN_SCOPES:
            raise invalid("scope", "must be admin, read, infrastructure, deploy, billing or sandbox")
        body: dict[str, Any] = {
            "scope": scope, "expires_in": None if expires_in is None else duration_ms(expires_in, "expires_in"),
        }
        if scope == "deploy":
            allowed = _sequence(workloads, "workloads", "workload IDs")
            if not allowed:
                raise invalid("workloads", "a deploy key requires a nonempty allowlist")
            seen: set[str] = set()
            for i, key in enumerate(allowed):
                path = f"workloads[{i}]"
                if not isinstance(key, str) or not key.startswith(("app/", "job/")):
                    raise invalid(path, "must have the form app/id or job/id")
                _check_dns_label(key.split("/", 1)[1], path)
                if key in seen:
                    raise invalid(path, "duplicate workload")
                seen.add(key)
            body["workloads"] = allowed
        elif workloads is not None:
            raise invalid("workloads", "only applies to deploy keys")
        if scope == "sandbox":
            body["labels"] = _check_labels(labels, "labels")
            if not body["labels"]:
                raise invalid("labels", "give a sandbox key at least one label")
            for field, names in (("secrets", secrets), ("connects_to", connects_to)):
                body[field] = [
                    _check_dns_label(name, f"{field}[{i}]")
                    for i, name in enumerate(_sequence(names, field, "names"))
                ]
        else:
            for field, value in (("labels", labels), ("secrets", secrets), ("connects_to", connects_to)):
                if value is not None:
                    raise invalid(field, "only applies to sandbox keys")
        return issue(self._transport, "/v3/tokens", body)

    def list(self) -> builtins.list[Token]:
        """Metadata of every active token (``value`` and ``bootstrap`` are ``None``)."""
        items = self._transport.paginate("/v3/tokens")
        return items_of(items, lambda item, path: Token._from_wire(item, path=path))

    def revoke(self, token_id: str) -> None:
        """Revokes the token (idempotent). Hosts that already joined with it stay enrolled."""
        self._transport.request("DELETE", f"/v3/tokens/{seg(check_opaque_id(token_id, 'token_id'))}", write="repeatable")
