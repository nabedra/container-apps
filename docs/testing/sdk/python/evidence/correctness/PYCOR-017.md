# PYCOR-017

## Code and performance review

- Verdict: UNVERIFIED
- Source: `status.py#Quantity/ClusterStatus/ClusterResources/ExecResult; handles.py#MachineHandle._load/PodInstance.__init__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Parsers preserve raw JSON and derive typed fields including allocatable/available and instance identity. Standard T8 samples machine and pod properties but does not check parity with independently fetched raw data. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Distinct full sentinel fixture, three no-change live comparisons with raw curl, exec split-stream payload and cross-field mutation.
- Performance: The required 60 s quiescence precondition has not been demonstrated.
