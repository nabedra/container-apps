# Connections

Part of [cluster](../cluster.md).

## `Connection`

Allows `source` to reach `target`'s `PodSpec` `port`. Cross-app traffic is denied by default; `metrics_port` is never exposed to other apps.

```python
Connection(
    source: str,
    target: str,
    *,
    protocol: Literal["tcp", "udp"] = "tcp", # optional
    bidirectional: bool = False,           # optional
    name: str | None = None,               # optional; derived ID if absent
)

connection.id: str                         # name or canonical source->target/protocol
```

Internal DNS: `<app-id>.internal` resolves to the app's ready pods (replaces the legacy `<pod>.<app>.internal`). Name resolution does not grant network authorization; nftables enforces connections over WireGuard.

## `ConnectionCollection` — `cluster.connections`

```python
connections.list(
    *,
    app_id: str | None = None,              # optional; source or target
) -> list[Connection]

connections.get(connection_id: str) -> Connection
connections.deploy(connection: Connection, *, expected_revision: int | None = None) -> Deployment # optional CAS
connections.remove(connection_id: str, *, expected_revision: int | None = None) -> None # optional CAS
```

Routes and app-local volumes are managed through `apps.deploy()` to maintain one source of truth. No duplicate top-level route CRUD.

## Examples

### Web app → API → Postgres

`web` is public (has a route), `api` is internal and talks to `db`. Nothing can reach `db` except `api`.

```python
from nabedra_container_apps import App, Connection, PodSpec, Route, Secret

web = App(
    "web", 
    pod_spec=PodSpec(
        image="ghcr.io/acme/web:1.0",
        env={"API_URL": "http://api.internal:8080"},
    ), 
    routes=[Route("acme.com")])

api = App(
    "api", 
    pod_spec=PodSpec(
        image="ghcr.io/acme/api:1.0",
        env={
            "DATABASE_URL": "postgres://app@db.internal:5432/app",
            "DB_PASSWORD": Secret("db-password"),
        },
    )
)

db = App(
    "db", 
    pod_spec=PodSpec(
        image="postgres:16", 
        port=5432
    )
)

cluster.deploy(web, api, db)

cluster.connections.deploy(Connection("web", "api"))   # id "web->api/tcp"
cluster.connections.deploy(Connection("api", "db"))    # id "api->db/tcp"
```

Result:

| From | To | Allowed? |
|---|---|---|
| `web` | `api.internal:8080` | yes |
| `api` | `db.internal:5432` | yes |
| `web` | `db.internal:5432` | no: DNS resolves, the packet is dropped |
| `db` | `api.internal:8080` | no: connections are one-way |
| internet | `db` | no: `db` has no route |

### Two-way traffic

Two apps that both open connections to each other, e.g. a coordinator and its workers calling back:

```python
cluster.connections.deploy(
    Connection("coordinator", "worker", bidirectional=True, name="coord-worker")
)
```

Reply packets on an allowed connection always flow back; `bidirectional` is only needed when *both* sides initiate.

### UDP

```python
cluster.connections.deploy(Connection("api", "statsd", protocol="udp"))  # id "api->statsd/udp"
```

### Inspect and remove

```python
cluster.connections.list(app_id="db")       # everything that touches db
cluster.connections.get("api->db/tcp")
cluster.connections.remove("web->api/tcp")  # web can no longer reach api
```

Removing a connection blocks new traffic on that path; both apps keep running.
