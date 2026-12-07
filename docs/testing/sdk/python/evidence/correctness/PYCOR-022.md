# PYCOR-022

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.__init__/save_profile and transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: SDK stores configuration, connections and cursor state in memory and profiles are an explicit write. Blueprint.save is an explicit user file operation and T8 invokes it, so audit boundaries need to record those intentional test actions. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live full audit with scoped expected files and eight independent live scaling processes over five minutes, cache-writing mutation.
- Performance: Five-minute eight-process, 400-scale progress check unmeasured.
