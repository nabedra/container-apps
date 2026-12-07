# PYCOR-003

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.save_profile/load_profile; credentials.py#write_contexts/lookup_context`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The save stores all endpoints, bearer and CA. It rewrites sorted JSON and preserves existing structurally equivalent contexts. The hosted live driver saves two contexts, restarts a fresh process with its first endpoint stopped, compares ID and checks preserved secondary data. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Observed hosted result, comparison of unchanged profile bytes using original file representation, CLI context listing and first-endpoint-only mutation.
- Performance: No separate performance obligation.
