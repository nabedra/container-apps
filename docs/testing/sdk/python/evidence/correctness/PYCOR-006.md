# PYCOR-006

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#_Validator.run/app and units.py#is_valid_name; daemon/src/state/blueprint.rs#valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The SDK rejects uppercase and underscore names permitted by the daemon validator. A direct public plan currently serializes without Blueprint.validate, so a client-rejected name may proceed to the daemon. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Resolve conflicting naming requirements. Run 60 corpus cases, five-path aggregation, socket audit and duplicate-pod mutation.
- Performance: Zero network effects of all 60 validation cases unmeasured.
