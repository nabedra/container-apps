# PYCOR-012

## Code and performance review

- Verdict: FAIL
- Source: `cluster.py#Cluster.__init__ and handles.py#RegistryCollection.test/CellHandle.drain; daemon/src/api/admin.rs#top_action`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The daemon explicitly returns unavailable for registry test and cell drain because those features are unshipped, while the SDK exposes both methods. This conflicts with release-dependent presence criteria. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Reference extraction, comparison of every method and parameter, release cut inventory and registry-method mutation.
- Performance: No separate performance obligation.
