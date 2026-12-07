# PYCOR-008

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Capacity.to_dict, Resources.to_dict and _cpu`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The previous CPU encoder converted integer cores to float. The repaired round preserved zero, one and two as int and 0.25/2.5 as float in app capacity and pod resources on real HTTPS. The same test checks 8Gi and 250ms. [45d2a75 wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260).
- Outstanding: Test all 40 duration, size and CPU fields across SDK JSON, wire and live export, plus millicore mutation.
- Performance: No separate performance obligation.
