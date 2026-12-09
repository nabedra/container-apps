# Tokens

Part of [cluster](../cluster.md).

## `TokenCollection` — `cluster.tokens`

```python
TokenScope = Literal["admin", "read", "infrastructure", "join-as-worker", "join-as-controller"]

tokens.create(
    *,
    scope: TokenScope,
    expires_in: Duration | None = None,     # optional; admin/read no expiry unless set
    max_uses: int | None = None,            # optional; join-* scopes default to one use
    labels: Mapping[str, str] | None = None, # optional; join-as-worker only, labels for every host that joins with it
) -> Token

tokens.list() -> list[Token]                 # metadata; value=None
tokens.revoke(token_id: str) -> None
```

Join tokens (`join-as-worker`, `join-as-controller`) default to a 15-minute expiry and one use when omitted; they cannot be unlimited. `max_uses` applies to join scopes only. `machines.invite(role="worker")` issues a `join-as-worker` token and `role="controller"` issues a `join-as-controller` token. Admin/read/infrastructure keys are one-time displayed credentials and cannot be used for enrollment. Read tokens cannot mutate cluster state. An `infrastructure` key is for a URL handler that answers machine and volume events (handler pods get one from the daemon automatically) ([machine autoscaling](machines/autoscaling.md), [volumes](app/volumes.md#provisioning)): it can read machines and volumes, issue worker invites, drain and remove workers, and answer volume events; it cannot deploy, read secrets, invite controllers or remove control-plane voters. Revoking tokens is idempotent; revoking a join token is not retroactive removal of already enrolled hosts.

`tokens.create()` and `machines.invite()` are safe to call again after a `TransportError`, with nothing to clean up. A token is created inactive and only becomes usable once the SDK has received its value and confirmed it in a second request, which `create()` and `invite()` send internally. A token whose value never reached the caller is never confirmed and is deleted after 5 minutes.

## Result types

Read-only snapshots returned by the cluster.

```python
class Token:                                # one-time credential issuance / metadata
    id: str
    scope: TokenScope
    value: str | None                      # present only at issuance; redact repr
    bootstrap: str | None                  # join-* scopes, at issuance only: shell script that installs nca and joins; pass as user-data
    expires_at: datetime | None
    uses_left: int | None
```
