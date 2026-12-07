# PYCOR-021

## Code and performance review

- Verdict: FAIL
- Source: `handles.py#JobCollection.create/get/list, CronCollection.run/history and JobRun.status`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Job and cron methods construct `JobRun` from response JSON. The hosted end-to-end suite exercises one live job and cron and passed again on the laptop. Before the run-list repair, the installed SDK returned three distinct IDs from job creation, then listed four job-definition wrappers as run objects with empty IDs. A separate live manual cron completed and remained absent from both raw and SDK cron history. [Hosted wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [laptop end-to-end](../laptop-2026-12-07/t8-wsl-3.14.jsonl), [baseline job list](../laptop-2026-12-07/jobs-before.txt), [manual cron](../laptop-2026-12-07/cron-history-observations.jsonl).
- Verification (2026-12-07): The repair adds a paged SDK run-list route alongside the existing job-definition route. The integrated daemon and fixed wheel returned each of three created runs once with matching get/status states. A two-attempt run appeared once at attempt 2, raw limit-1 pages were ordered, and the existing job-spec route returned its five definition rows. Scripted `r-42` status used its run identifier. The altered job-name build failed. On the prior daemon, the fixed SDK surfaced `NotFoundError` for the unavailable run-list route. [Upgrade and fingerprints](../laptop-2026-12-07/jobs-upgrade.txt), [integrated job observations](../laptop-2026-12-07/final-jobs-observations.jsonl), [run-ID control](../laptop-2026-12-07/control-job-name.txt).
- Outstanding: Durably associate a manual run with its originating cron using a compatible protocol and verify that it appears in history.
- Performance: No separate performance obligation.

## Beta blocker run (2026-12-07)

Verdict: PARTIAL_PASS

- Tester: Claude Sonnet 5.5, branch bbt/jobs-crons. Tested daemon commit `a6429329fd37b1458a09fd1862e98316d19c6452` (bb/jobs-crons), debug build `cargo build --locked`.
- Live, 3 VMs with the new daemon, installed SDK from `sdk/python/src`, `docs/testing/sdk/python/helpers/laptop/conformance.py` cases `job-id-wire`, `jobs` and `cron-history` through [bbt_wave_c_pycor021.sh](../../helpers/laptop/bbt_wave_c_pycor021.sh). All three exited without assertion or traceback ([pycor021.txt](assets/PYCOR-021/pycor021.txt) is empty because the cases print only into `SDK_REVIEW_REPORT`, which I did not set; the exit status per case was not recorded, absence of a traceback is the evidence). These cases assert: 3 distinct run ids each listed once, `get` equals `status`, retrying run at attempt 2, run list equals the raw `job-runs` list, scripted `r-42` handle, and `crons.run` handle present in SDK history and equal to the raw history list (the daemon change of COR-101 supplies the manual entry).
- Missing for PASS: the negative control (handle named after the job), an evidence record with per-case output (rerun with `SDK_REVIEW_REPORT` set).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`; SDK from `sdk/python/src`. Host `uptime` at start: `19:26:26 up 1 day, 9:31, load average: 13.27, 14.11, 10.67`.
- Command: [bbt_wave_c_pycor021.sh](../../helpers/laptop/bbt_wave_c_pycor021.sh) pattern, cases `job-id-wire`, `jobs`, `cron-history` of `conformance.py` against live cluster A, each once, with `SDK_REVIEW_REPORT` set. Exit codes 0, 0, 0 ([exit codes](assets/PYCOR-021/final-gap-exit-codes.txt)); per-case output in [report](assets/PYCOR-021/final-gap-report.jsonl): scripted HTTPS endpoint answering run id `r-42` gives `run.id == "r-42"` and `status()` requests `/v1/apps/app/jobs/r-42`; 3 `jobs.create` calls return 3 distinct run ids, each listed once, `jobs.get` equals `run.status()`, the retrying run is listed once at attempt 2, the run list equals the raw `job-runs` pages (limit 1); the manual cron run `cm-bbe86d03385694b2-...` is present in the SDK history and the SDK history equals the raw history.
- Negative control (SDK copy in a separate discarded worktree: `JobRun.id` named after the job, `self.id = str(self.raw.get("job", ""))`): `job-id-wire` exits 1 with `AssertionError` at `assert run.id == "r-42"`. [Output](assets/PYCOR-021/final-gap-negative-control.txt).
