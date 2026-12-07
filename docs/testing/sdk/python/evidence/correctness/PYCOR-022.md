# PYCOR-022

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.__init__/save_profile and transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: SDK stores configuration, connections and cursor state in memory and profiles are an explicit write. Blueprint.save is an explicit user file operation and T8 invokes it, so audit boundaries need to record those intentional test actions. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): All 17 installed-wheel end-to-end live tests passed under a write/bind audit. The sole SDK event was the test's explicit `Blueprint.save` output and there were zero unsolicited writes. In the independent process campaign, all eight processes read their own scaling result across 400 changes. A rebuilt wheel with response caching recorded eight unsolicited writes and failed the audit. [Full live audit](../laptop-2026-12-07/audit-t8-results.jsonl), [eight-process witness](../laptop-2026-12-07/concurrency-observations.jsonl), [matched cache control](../laptop-2026-12-07/audit-cache-results.jsonl).
- Verification (2026-12-07): A repeated installed 17-test audit ran with dedicated empty HOME, temp and working directories. All three file inventories stayed identical. [Scoped inventory and audit](../laptop-2026-12-07/audit-inventory-results.jsonl).
- Outstanding: The specified full-suite audit requires zero events outside profile saves. The specified suite explicitly calls `Blueprint.save` and recorded its output write.
- Performance: The parallel process campaign completed in 294.238 s with 400 matching readbacks. Full audited end-to-end tests completed in 14.832 s.
