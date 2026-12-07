# PYFT-004 Writes are resent only when safe

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.request/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire 30 non-retryable error cases and six success cases logged one write each. SDK stops reusing an ambiguous stale connection within the same endpoint attempt and records uncertain outcomes across failover. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). The installed three-endpoint HTTPS script ran six writes against five terminal codes and observed one request per call. Across the same six writes, closed and unavailable cases used three sends, unknown outcomes used four and successes used one. The rebuilt conflict retry sent two requests and failed the same one-request assertion. [Measured route matrix](../laptop-2026-12-07/retry-observations.jsonl), [conflict retry control](../laptop-2026-12-07/control-retry-conflict-v2.txt).
- Outstanding: none
- Performance: Observed single request in the 36 terminal cases. Retry caps across all fault patterns pending.
