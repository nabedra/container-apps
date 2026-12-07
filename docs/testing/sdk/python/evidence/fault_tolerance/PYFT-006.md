# PYFT-006 A cut response never hangs or passes

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport._exchange and _lines`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Scripted declared-length cuts passed for status, apply and instance logs. The new response check rejects partial bodies, and log EOF before declared length raises. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): The baseline installed wheel converted a missing terminating chunk into clean EOF. The repaired wheel raised `TransportError` after delivering exactly the available lines in 20 cut chunked follows on each of CPython 3.11–3.14. A focused regression failed against the earlier wheel with `StopIteration` and passed against the repaired wheel. [Baseline](../laptop-2026-12-07/follow-before.txt), [baseline regression](../laptop-2026-12-07/chunk-regression-before.txt), [fixed runs](../laptop-2026-12-07/stream-3.14-observations.jsonl).
- Outstanding: Full 480 outcomes (6 cuts × 4 calls × 20 seeds), checksummed failover and incomplete-read mutation.
- Performance: The 20 chunked cuts on each installed interpreter ended promptly. The complete 32 s bound across the declared 480 cases remains unmeasured.
