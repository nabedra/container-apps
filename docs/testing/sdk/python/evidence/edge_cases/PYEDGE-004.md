# PYEDGE-004

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#BlueprintCollection.apply/plan and Collection.create/update; units.py#is_valid_name`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Blueprint senders serialize without local validate. The DNS regex accepts a leading digit. Some invalid values are coerced or reach the wire from the sender. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: All 60 invalid values over six sender families, RFC boundary, five live server-only invalid responses, name-check mutation.
- Performance: Required zero wire requests for local validation failures unmeasured.
