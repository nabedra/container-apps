# Registries

Part of [cluster](../cluster.md).

Credentials for pulling private images. Public images need none. This is cluster configuration, like [secrets](secrets.md), not a workload: it is set, never deployed, and never rolls anything out. Image building and registry hosting are outside the SDK.

## Matching

A registry login is keyed by host. An image uses the login whose host matches the image reference's registry host: `ghcr.io/acme/api:1.0` uses `ghcr.io`, `123.dkr.ecr.us-east-1.amazonaws.com/api` uses that full host. Docker Hub images (`postgres:16`, `acme/api`) match `docker.io`. One login per host; there is no per-app override and no `PodSpec` field for it.

```python
cluster.registries.set("ghcr.io", username="acme-bot", password=os.environ["GHCR_TOKEN"])
```

## `RegistryCollection` — `cluster.registries`

```python
registries.set(
    host: str,                              # e.g. "ghcr.io"; normalized lowercase, no scheme or path
    *,
    username: str,
    password: str,                          # plaintext; stored encrypted, write-only
) -> RegistryInfo                           # idempotent create/change
registries.list() -> list[RegistryInfo]
registries.get(host: str) -> RegistryInfo
registries.remove(host: str) -> None        # idempotent for a missing host
registries.test(host: str) -> CheckResult   # test connectivity/authentication
```

- Identical `set` is a no-op. Changing a login never restarts pods; it applies to the next pull.
- `password` is write-only, like `secrets.set()`: stored encrypted, never returned, logged or included in events. To rotate, call `set` again with the new token.
- `remove` never stops running pods. Later pulls from that host are anonymous and fail if the image is private.
- A missing or wrong login surfaces at deploy time: resolving the tag to a digest fails with an authentication error, and the deploy commits nothing.
- Native ECR/ACR/GAR credential providers are deferred. Static username/token authentication only; expiry and rotation are the operator's responsibility until a provider exists.

## Result types

```python
class RegistryInfo:                         # never contains the password
    host: str
    username: str
    updated_at: datetime
```
