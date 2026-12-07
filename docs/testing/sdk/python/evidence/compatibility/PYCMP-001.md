# PYCMP-001

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.connect and handles.py#MachineCollection.list`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The 6 scripted version sets passed after the repair. Baseline accepted major mismatches and did not request machines. The live driver compares all three daemon versions with nca version. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live version equality and final-build run pending.
- Performance: One authenticated status request and one machines request for the three-member fixture.
