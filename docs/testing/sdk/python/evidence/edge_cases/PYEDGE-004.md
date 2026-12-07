# PYEDGE-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#BlueprintCollection.apply/plan and Collection.create/update; units.py#is_valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The former senders bypassed local validation. Plan, apply and CRUD now use a shared wire validator for fields and local objects without treating references to existing server objects as invalid. New wire cases cover 60 values across four payload senders and validation, 10 replica and 10 token expiry failures, and the maximum legal DNS label.
- Outstanding: Run the new wire positive and local-name mutation. Add all specifically named enum kinds across applicable public senders and five genuinely server-only live invalid responses. The six senders have different signatures, so not every field can be passed to every one.
- Performance: Required zero wire requests for local validation failures unmeasured.
