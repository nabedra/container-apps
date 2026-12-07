# EDGE-023 Single-retry check with long timeout

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`probe` in health.rs](../../../../../daemon/src/machine/health.rs#L57), [`watch` in health.rs](../../../../../daemon/src/machine/health.rs#L176), [`validate_spec` in admin.rs](../../../../../daemon/src/api/admin.rs#L675).
- Verification: Health watchers await each probe and apply configured failure counts and timeouts. Probe transport handlers handle their own timeout and scheduling. Existing readiness/liveness tests use fake runtime. [t4_workload_lifecycle.rs](../../../../../daemon/tests/t4_workload_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No live 4-second response, 5–7-second removal or 60-second concurrent-probe trace.
- Verification (2026-12-07 final core follow-up): The direct pod write with health check retries=0 returned HTTP 200 instead of invalid. Measured scope 0.068 s. One failing liveness or readiness check, hanging and slow probes, timing and no-overlap oracle. [Saved local witness](../laptop-followup/core-salvaged-EDGE-023-attempt-1.ndjson)
- Outstanding: Run real slow/hung readiness, a single liveness failure, and zero-retry validation with endpoint concurrency witness.

## Beta blocker run (2026-12-07)

- Verdict: FAIL
- Tested commit: `bb/admission` 4978cd6 (tester branch `bbt/admission`).
- Driver: [stage_023.sh](../../helpers/edge_cases/ADMISSION/stage_023.sh) on the live fixture (3 Docker machines); endpoint is a threaded Python server logging OPEN and CLOSE per check (CLOSE written when the client disconnects). Logs in [assets/EDGE-023](assets/EDGE-023/).
- Readiness (`retries=1`, interval 2s, timeout 5s): first check answered after 4.0 s and the instance stayed in DNS (0 empty samples before the hang). Then the endpoint hung: the instance left DNS 5.73 s after the hang started (limit 5 to 7 s). Over 12 checks the endpoint log shows 0 overlapping checks and each hung check closed at its timeout (4.99 to 5.00 s, never earlier); checks start 7.0 s apart. [probe.log](assets/EDGE-023/probe.log), [watch.log](assets/EDGE-023/watch.log).
- `retries: 0` is refused (`nca blueprint apply` and `plan` exit 1; also 53-case sim corpus).
- FAIL: a liveness check with `retries=1` that fails once. The failing check ran about 1.3 s after the trigger and the container was stopped (Exited 128), but it was running again only 12.6 s after the trigger, outside the required interval + timeout + 5 s = 9 s. It restarted exactly once (no second restart in 20 s). [lv-run.txt](assets/EDGE-023/lv-run.txt). The laptop was loaded; the delay looks like a fixed restart backoff of about 10 s rather than load.

### Retest on beta/launch-blockers 71bfb9f (2026-12-07)

- Verdict: PASS
- Live (3 machines, load average 11.6 at start): liveness with `retries=1` failing once: the container was down and running again 1.9 s after the trigger (limit 9 s), exactly once, no second restart in 20 s. [lv-run.txt](assets/EDGE-023/retest/lv-run.txt). Readiness unchanged: instance left DNS +5.30 s after the hang began, 12 checks with no overlap, hung checks closed at 5.0 s. `retries: 0` refused (exit 1). [stage.out](assets/EDGE-023/retest/stage.out)
