# PYCOR-006

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#_Validator.run/app and units.py#is_valid_name; daemon/src/state/blueprint.rs#valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The daemon name admission and SDK name rule now both reject non-DNS-safe names and oversized ordinals. SDK validators distinguish self-contained documents from partial changes that can reference existing resources. The 60-value scripted sender corpus covers names, units, numbers, enums and replica counts. A 60-document laptop run compared local construction and validation with the stock daemon HTTPS plan route. The local validator performed zero socket calls and the two surfaces disagreed on 15 documents. The daemon accepted several locally invalid values. The recorded cases pair each exact path and error message, including duration units, request units and probe values. [Case table](../laptop-2026-12-07/validation-observations.jsonl).
- Outstanding: Align live server validation with the supported SDK spec, verify five independent field diagnostics on a combined invalid blueprint and run the matched duplicate-name regression.
- Performance: Zero network effects of all 60 validation cases unmeasured.
