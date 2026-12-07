# PYCOR-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#_Validator.run/app and units.py#is_valid_name; daemon/src/state/blueprint.rs#valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The daemon name admission and SDK name rule now both reject non-DNS-safe names and oversized ordinals. SDK validators distinguish self-contained documents from partial changes that can reference existing resources. The 60-value scripted sender corpus covers names, units, numbers, enums and replica counts.
- Outstanding: Compare 20 valid plus 40 independently defective self-contained blueprints against the unmodified daemon plan route. Assert five aggregated field paths, zero socket audit events and the duplicate-name mutation. State-dependent references and partial sends need separate fixtures.
- Performance: Zero network effects of all 60 validation cases unmeasured.
