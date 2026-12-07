# PYCOR-002

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.wait_for`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The initial wait re-raised a subclass on expiry. The repair caps sleeps, retries only TransportError and UnavailableError, and raises exact ContainerAppsError on deadline. A 500 ms listener-refusal test awaits hosted execution. [Baseline and round-one CI](https://github.com/nabedra/container-apps/actions/runs/47718474090).
- Outstanding: Five delayed quorum returns, proxy timestamps, no-retry auth, stopped-cluster full timeout and 30 s backoff mutation. An active three-endpoint connect still lacks a shared absolute wait deadline.
- Performance: ≤10 s after quorum available and 20 s for the timeout case are unverified.
