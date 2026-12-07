# PYCOR-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#_parse_endpoint and Transport.request; cluster.py#Cluster.connect`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: HTTPS normalization applies the default port and authenticated bootstrap iterates endpoints. Hosted live test exercises each position with a bound refusing address and a DNS-negative name, and records the all-refused bound. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Observed live position statuses, actual stopped daemon scenario, revoked token and first-only mutation.
- Performance: Required all-unreachable deadline of 95 s. Live driver records elapsed times.
