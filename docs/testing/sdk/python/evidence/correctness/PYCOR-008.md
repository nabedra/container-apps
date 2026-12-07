# PYCOR-008

## Code and performance review

- Verdict: FAIL
- Source: `specs.py#Capacity.to_dict, Resources.to_dict and _cpu`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Capacity and Resources call _cpu, which converts an integer core count to float before serialization. JSON changes the text and the Python type even though the number compares equal. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Test all 40 duration, size and CPU fields across SDK JSON, wire and live export, plus millicore mutation.
- Performance: No separate performance obligation.
