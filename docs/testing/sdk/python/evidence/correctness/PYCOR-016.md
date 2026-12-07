# PYCOR-016

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#ResourceHandle._modify and _PodSpan.get; transport.py#seg`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Path segments are encoded. The partial-update repair eliminates the preflight GET on versioned handles and adds a one-request assertion. Snapshot-less handles still require a GET before writing and blueprint diff can read history then plan, exceeding the one-request guarantee.
- Outstanding: Every-method wire routing, counting adjusted to identify composite calls, 20 live proxy cases, 50 no-I/O handle observations and status-cache mutation.
- Performance: Known two-request path for _modify. Comprehensive counts pending.
