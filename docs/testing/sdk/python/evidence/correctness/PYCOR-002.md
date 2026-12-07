# PYCOR-002

## Code and performance review

- Verdict: PASS
- Source: `cluster.py#Cluster.wait_for`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The initial wait re-raised a subclass on expiry. The repair caps sleeps, retries only TransportError and UnavailableError, and raises exact ContainerAppsError on deadline. A 500 ms listener-refusal test awaits hosted execution. [Baseline and round-one CI](https://github.com/nabedra/container-apps/actions/runs/47718474090).
- Verification (2026-12-07): With all three daemons stopped, a counting proxy recorded 16 attempts before two voters were started at 60 s in every run. All five waits returned the expected cluster ID. A revoked fixture token raised exact `AuthenticationError` after one proxied request. The fully stopped cluster raised exact `ContainerAppsError` after 20 s. The rebuilt 30 s poll control violated the 10 s bound after the scripted status endpoint became available. [Live delayed quorum and timeout](../laptop-2026-12-07/fault-live-observations.jsonl), [revoked token and matched poll control](../laptop-2026-12-07/wait-for-extra-observations.jsonl).
- Outstanding: none
- Performance: Five returns were 0.467–0.722 s after the first successful operator status. The stopped timeout was 20.0003 s and the matched control took 29.138 s after availability.
