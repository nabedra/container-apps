# PYCOR-005

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#Lifecycle.to_dict/from_dict and Blueprint.to_dict/from_dict/load/save`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Lifecycle command strings and argv now compare by equivalent wire command; the two new round trips passed. SDK still parses Pod(image=Image(...)) into a string, so equality against the original valid spec can fail. The new live body fixture shows equality for a scoped blueprint. [45d2a75 wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260), [real-cluster run](https://github.com/nabedra/container-apps/actions/runs/47720770054).
- Outstanding: Empty, every-field and 10 seeded round trips, live every-field export and dropped drain_timeout negative.
- Performance: No separate performance obligation.
