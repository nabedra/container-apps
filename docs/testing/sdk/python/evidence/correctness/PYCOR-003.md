# PYCOR-003

## Code and performance review

- Verdict: PASS
- Source: `cluster.py#Cluster.save_profile/load_profile; credentials.py#write_contexts/lookup_context`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The save stores all endpoints, bearer and CA. It rewrites sorted JSON and preserves existing structurally equivalent contexts. The hosted live driver saves two contexts, restarts a fresh process with its first endpoint stopped, compares ID and checks preserved secondary data. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). A fresh installed process with only HOME set reopened p1 and read the same cluster ID while its first daemon was stopped. The saved token and CA matched. Replacing p1's token left p2's original JSON bytes unchanged, and the stock CLI listed both profiles. The rebuilt first-only profile wheel failed in the same stopped-first fixture. [Live observations](../laptop-2026-12-07/focused-other-exact-observations.jsonl), [matched control](../laptop-2026-12-07/control-profile.txt).
- Outstanding: none
- Performance: No separate performance obligation.
