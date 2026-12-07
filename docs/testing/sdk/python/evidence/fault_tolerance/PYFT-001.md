# PYFT-001 Failover when an endpoint fails mid-session

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport._order/request/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: On the three-voter fleet at `9efeafb` and `5520195`, all 15 live cases passed (five each for stopped daemon, paused VM and host firewall dropping the selected endpoint). Each case completed one read, one guarded scale and ten subsequent reads. The test verified the SDK preference and physical fault target directly. The scratch SDK always trying its first endpoint made the next read take 3.007 s, exceeding the two-second bound as intended. [Fleet timing artifact](https://github.com/nabedra/container-apps/actions/runs/47734776852/job/146353177037), [live negative control](https://github.com/nabedra/container-apps/actions/runs/47735960649). Fifteen December 7 stopped-daemon, paused-container and isolated-endpoint cases passed on the WSL three-voter fleet. The case checked preferred endpoint before the fault and captured the read, write and ten follow-up timings. [Laptop run](../laptop-2026-12-07/restart.txt), [replay measurements](../laptop-2026-12-07/restart-observations.jsonl).
- Outstanding: Correlate the last pre-fault call with the serving daemon's request log for each case.
- Performance: At `9efeafb`, the maximum first-read time was 5.009 s, guarded-scale time 2.829 ms and subsequent-read time 0.627 ms. The rubric allows 35 s for initial calls and 2 s for subsequent reads.
