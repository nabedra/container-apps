# PYCOR-021

## Code and performance review

- Verdict: UNVERIFIED
- Source: `handles.py#JobCollection.create/get/list, CronCollection.run/history and JobRun.status`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Job and cron methods construct JobRun from response JSON and status targets its run path. T8 exercises one real job and cron but has been pending in the new fleet. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Scripted r-42 case with subsequent status request, three distinct live jobs and equivalent history/curl, job-name mutation.
- Performance: No separate performance obligation.
