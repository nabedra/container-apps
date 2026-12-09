# Routes

Part of [app](../app.md).

## `Route`

Public HTTP(S) ingress to an app, configured by the daemon via Caddy.

```python
Route(
    domain: str,
    *,
    path: str = "/",                       # optional; path prefix
    https: bool | Literal["internal"] = True, # optional; ACME / HTTP / internal CA
)

route.id: str                              # derived from canonical domain + path; read-only
```

Domain is a hostname without scheme. Traffic goes to the app's `PodSpec` `port`. Routes are declared inside `App`; `(domain, path)` must be unique cluster-wide. Only ready pods receive traffic. DNS records, public IPs, ACME reachability and external HA load balancing are operator responsibilities.
