# PYFT-007

## Code and performance review

- Verdict: UNVERIFIED
- Source: `cluster.py#Cluster.wait_ready/wait_for and handles.py#MachineCollection.wait_for/JobRun.wait`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: All four waits now share an absolute deadline through in-flight calls and queueing. The 590e2fb real HTTPS suite passed exact ContainerAppsError expiry in all four shortened cases, job recovery after one transient unavailable, immediate NotFound on deletion, and immediate TransportError after disconnect. [Shared wait witnesses](https://github.com/nabedra/container-apps/actions/runs/47724538353/job/146319617495).
- Outstanding: Five live 20-second false conditions and five condition transitions for each wait, paused endpoint deadline, real deleted run behavior and ignores-timeout mutation.
- Performance: All four scripted 0.2 s deadlines arrived under 1 s. The full 20–51 s false and 10–15 s success intervals require live measurements.
