# Secrets

Part of [cluster](../cluster.md).

## `Secret`

Reference to a stored secret, not the secret value.

```python
Secret(name: str)
secret.name: str
```

Example: `env={"DB_PASSWORD": Secret("db-password")}`. Actual values are set separately via `cluster.secrets.set()`. Declarations, deployment diffs, events and logs must never contain secret plaintext. Secret version changes roll out only affected workloads.

## `SecretCollection` — `cluster.secrets`

```python
secrets.list() -> list[SecretInfo]
secrets.get(name: str) -> SecretInfo         # metadata only
secrets.set(name: str, value: str) -> SecretInfo # idempotent create/change
secrets.rotate(name: str, value: str) -> SecretInfo # explicit version rotation
secrets.remove(name: str) -> None
```

Identical `set` is a no-op; `rotate` creates a new version even if value is unchanged. No read-plaintext method. Reject deletion of referenced secrets. Secret writes return only metadata and are never included in normal deployment diffs.

## Result types

Read-only snapshots returned by the cluster.

```python
class SecretInfo:                           # never contains secret plaintext
    name: str
    version: int
    updated_at: datetime
```
