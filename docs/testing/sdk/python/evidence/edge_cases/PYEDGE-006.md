# PYEDGE-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Blueprint.save/load/validate and transport.py#Transport.request/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Request serialization produces one bytes body. The hosted live test generates seed-1 payloads near 3.9 and 4.1 MiB, checks zero replicas, file equality, revisions and elapsed times. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Observed real daemon body acceptance/rejection and Python memory peaks, 1 MiB cap mutation.
- Performance: Targets 10 s validate, 60 s each plan/apply, <10× allocation and 35 s rejection. Measurements pending.
