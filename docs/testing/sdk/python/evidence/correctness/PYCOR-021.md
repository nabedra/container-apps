# PYCOR-021

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#JobCollection.create/get/list, CronCollection.run/history and JobRun.status`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Job and cron methods construct `JobRun` from response JSON. The hosted end-to-end suite exercises one live job and cron and passed again on the laptop. Before the run-list repair, the installed SDK returned three distinct IDs from job creation, then listed four job-definition wrappers as run objects with empty IDs. A separate live manual cron completed and remained absent from both raw and SDK cron history. [Hosted wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [laptop end-to-end](../laptop-2026-12-07/t8-wsl-3.14.jsonl), [baseline job list](../laptop-2026-12-07/jobs-before.txt), [manual cron](../laptop-2026-12-07/cron-history-observations.jsonl).
- Verification (2026-12-07): The repair adds a paged SDK run-list route alongside the existing job-definition route. The integrated daemon and fixed wheel returned each of three created runs once with matching get/status states. A two-attempt run appeared once at attempt 2, raw limit-1 pages were ordered, and the existing job-spec route returned its five definition rows. Scripted `r-42` status used its run identifier. The altered job-name build failed. On the prior daemon, the fixed SDK surfaced `NotFoundError` for the unavailable run-list route. [Upgrade and fingerprints](../laptop-2026-12-07/jobs-upgrade.txt), [integrated job observations](../laptop-2026-12-07/final-jobs-observations.jsonl), [run-ID control](../laptop-2026-12-07/control-job-name.txt).
- Outstanding: Durably associate a manual run with its originating cron using a compatible protocol and verify that it appears in history.
- Performance: No separate performance obligation.
