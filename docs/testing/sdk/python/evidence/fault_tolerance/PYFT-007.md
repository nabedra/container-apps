# PYFT-007

## Code and performance review

- Verdict: FAIL
- Source: `cluster.py#Cluster.wait_ready/wait_for and handles.py#MachineCollection.wait_for/JobRun.wait`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The waits now construct exact ContainerAppsError on their normal expiry. Cluster.wait_for retries only transport/unavailable. Running waits other than Cluster.wait_for can still abort early on transient failures; oversized calls can exceed their remaining budget.
- Outstanding: Five real repetitions per wait, condition transitions and paused endpoint case, run deletion, watchdog mutation.
- Performance: 20–51 s false-condition bounds and 10–15 s success intervals unverified.
