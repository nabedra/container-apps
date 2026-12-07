# PYCMP-002

## Code and performance review

- Verdict: PASS
- Source: `errors.py#error_from_response and transport.py#Transport.request/stream`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At `e339e2b`, the normal installed SDK calls included a revoked read token (401), forbidden write (403), missing app (404), stale revision (409), server-only rejection (400) and a metric write to a voter without a Raft leader after two peers stopped (503). Each typed exception retained the status, code, message and request ID from the same real daemon response captured by curl. The wire suite passed 70 exact error/route pairs and three unknown or non-JSON answers. Changing the unavailable mapping to TransportError failed the exact-class check. [Live curl equivalence and wire controls](https://github.com/nabedra/container-apps/actions/runs/47738765590).
- Outstanding: none
- Performance: Request recorder showed one request for each complete error on these ten routes.
