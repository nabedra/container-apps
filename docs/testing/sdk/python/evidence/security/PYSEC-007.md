# PYSEC-007

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#Credentials.to_dict and specs.py#Blueprint.save/_Validator.run`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire suite passed four password types across five entry points with zero requests/files. Rejecting strings blocks previous implicit conversion into a named Secret. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live supported Secret form and targeted string-conversion revert to show the negative.
- Performance: 20 cases, zero requests and zero target files in the scripted run.
