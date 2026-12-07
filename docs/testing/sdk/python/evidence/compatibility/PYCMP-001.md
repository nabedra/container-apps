# PYCMP-001

## Code and performance review

- Verdict: PASS
- Source: `cluster.py#Cluster.connect and handles.py#MachineCollection.list`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Six scripted HTTPS scenarios passed at 45d2a75. Matching versions used authenticated status then machines requests. All four mismatched layouts raised the exact base exception naming both versions and the first incompatible machine, with no later request. The baseline at d24d577 failed the four mismatched cases because version checking was absent. Live Python 3.11–3.14 jobs all passed, and the 3.11 artifact records SDK machine versions matching nca version on all three voters at 1.0.0. [Baseline negative control](https://github.com/nabedra/container-apps/actions/runs/47717959026/job/146298623429), [45d2a75 wire](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146307668260), [live 3.11](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146308762900).
- Outstanding: none
- Performance: One authenticated status request and one machines request for the three-member fixture.
