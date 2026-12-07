# EDGE-019 Deleting an app with running jobs

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`delete_key` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L573), [jobs.rs](../../../../../daemon/src/state/jobs.rs), [`stop_pass` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L647).
- Verification: App removal reaches child state, while running attempt cancellation and container stop have independent job paths. The combined delete case needs a direct trace. T6 exercises live-like job and cron lifecycle without this exact deletion. [t6_jobs_crons_events_webhooks.rs](../../../../../daemon/tests/t6_jobs_crons_events_webhooks.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No 120-second cleanup or three-minute no-late-start observation.
- Verification (2026-12-07 final core follow-up): One ordinary job run was Running and its Docker ID was recorded. App deletion returned 200 in 0.0134 s. The same container ID and generation still appeared in docker ps past the 120 s absence deadline. Measured scope 122.056 s. Combined scheduled and immediate jobs, their cancellation events, three-minute guard and reuse check. [Saved local witness](../laptop-followup/core-salvaged-EDGE-019-attempt-1.ndjson)
- Outstanding: Run both long-running job kinds before deletion, inspect container absence, both cancelled outcomes/events and empty history after recreation.

## Beta blocker run (2026-12-07)

Verdict: FAIL

- Tester: Claude Sonnet 5.5, branch bbt/jobs-crons. Tested daemon commit `a6429329fd37b1458a09fd1862e98316d19c6452` (bb/jobs-crons), debug build `cargo build --locked`.
- Live, 3 VMs (`bbt-jobs`, 172.31.242), driver [edge019.py](../../../helpers/edge_cases/EDGE-019/edge019.py), run once. Trace: [edge019.jsonl](assets/EDGE-019/edge019.jsonl).
- Precondition held: an immediate job run (`sh -c "sleep 600"`) and an every-minute cron run (`sleep 300`) both `running`, 2 containers on m1.
- `nca app delete edel` answered in 0.076 s. First container removed between 57.7 and 63.0 s after the delete, the second between 120.5 and 125.8 s: the stops ran one after the other, each taking the full default 60 s grace (the sleep process ignores TERM as pid 1). The rubric deadline is 120 s: containers were NOT all gone at 120 s (absent at the 125.8 s poll).
- Everything else held: both runs read `cancelled`, the event log holds exactly 2 `job.cancelled` events (final: true), 0 `job.started` events for the app in the following 190 s, recreating the app shows an empty run list.
- Defect: with N non-TERM-handling job containers of one deleted app on a machine the machine needs N x 60 s; the stops should be issued concurrently (or the fixture with 2 runs passes only if each stops within 60 s of the delete).
- Missing besides: negative control (build that deletes only pods).

### Round 2 retest (2026-12-07, daemon `d4cb877d54cb214bf974f249f62c020c30118d00`, merged into bbt/jobs-crons)

Verdict: PARTIAL_PASS (round 1 FAIL fixed)

- Live, 3 VMs, same driver and fixture as round 1 (immediate `sleep 600` run plus every-minute cron run of `sleep 300`, both `running` on m1 before the delete). Host `uptime` at start: `17:39:01 up 1 day,  7:44,  1 user,  load average: 9.12, 10.57, 15.99`. Trace: [round2-edge019.jsonl](assets/EDGE-019/round2-edge019.jsonl).
- Observed: both containers gone between 63.6 and 68.8 s after `nca app delete` (round 1: 125.8 s). Both runs `cancelled`, exactly 2 `job.cancelled` events, 0 `job.started` in the next 190 s, recreated app shows an empty run list. The stops now run together (one 60 s grace).
- Missing for PASS: the negative control (a build that deletes only pods).

## Final gap round (2026-12-07)

- Verdict: PASS
- Tested: `beta/launch-blockers` bbb164b (clone `bbt/gap-live`), debug build `cargo build --locked`. Host `uptime` at start of the positive run: `19:28:29 up 1 day, 9:33, load average: 21.76, 16.49, 11.94`; of the control: `19:46:33 up 1 day, 9:51, load average: 1.48, 4.28, 6.81`.
- Driver: [edge019.py](../../helpers/edge_cases/EDGE-019/edge019.py) (now with `EDGE019_WINDOW` and `EDGE019_MACHINES` overrides), run once each on the live cluster. Positive run (3-machine cluster A): immediate `sleep 600` run and every-minute cron run (`sleep 300`) both `running` before the delete (2 containers); `nca app delete edel` answered in 0.133 s; both containers gone at 64.6 s (limit 120 s); both runs read `cancelled`; 2 `job.cancelled` events (`final: true`); 0 `job.started` events in the next 190 s; the recreated app shows an empty run list. [Trace](assets/EDGE-019/final-gap-positive.jsonl).
- Negative control (separate worktree, discarded, never committed): the `delete_key` branches for `Kind::App` and `Kind::Job` in `state/blueprint.rs` no longer set `stop = 1` on the app's runs (pods are still deleted). Installed on the 3 voters; same driver and fixture (cluster then had 5 machines, all polled): both runs `running` before the delete; 162 s after the delete both containers are still running, both runs still read `running`, and no new `job.cancelled` event appears. The control fails exactly where the build under test passes. [Trace](assets/EDGE-019/final-gap-negative-control.jsonl).
- Remaining: none.
