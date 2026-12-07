# PYCOR-005

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#Lifecycle.to_dict/from_dict and Blueprint.to_dict/from_dict/load/save`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Lifecycle accepts a command string and serializes argv, then parsing returns the argv list; value equality of a valid original and parsed blueprint fails. The wire suite passed apply payload equality for one ordinary blueprint. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Empty, every-field and 10 seeded round trips, live every-field export and dropped drain_timeout negative.
- Performance: No separate performance obligation.
