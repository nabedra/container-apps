# PYSEC-007

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#Credentials.to_dict and specs.py#Blueprint.save/_Validator.run`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire suite passed four password types across five entry points with zero requests/files. Rejecting strings blocks previous implicit conversion into a named Secret. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): The fixed installed SDK applied a live blueprint with a registry password supplied as a `Secret` reference. All expected registry fields matched the reference on export. [Live blueprint comparison](../laptop-2026-12-07/codec-entire-observations.jsonl).
- Verification (2026-12-07): The installed fixed wheel rejected string, bytes, integer and missing password inputs on `to_dict`, `validate`, `save`, `plan` and `apply`, with zero requests and zero target files. [Installed HTTPS trace](../laptop-2026-12-07/final-wire-observations.jsonl).
- Outstanding: Targeted string-conversion altered-build control.
- Performance: 20 cases, zero requests and zero target files in the scripted run.
