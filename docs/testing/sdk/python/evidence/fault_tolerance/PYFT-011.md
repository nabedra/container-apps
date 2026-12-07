# PYFT-011 Error class follows what is known

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/fault_tolerance.csv)

## Code and performance review

- Verdict: PASS
- Source: `transport.py#Transport.request retry provenance`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire outcome grid passed the mixed receive/close, unavailable and refused permutations for reads and apply, with the all-refused combination verified only during connect. The repaired priority places uncertainty above unavailable. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Verification (2026-12-07): Updated installed-wheel matrix passed all 27 endpoint patterns for reads and writes, including the two all-refused cases through an already-connected handle. With two voters stopped, the existing live handle raised `UnavailableError` after the server's leader wait. After all three stopped, it raised `TransportError`. The rebuilt outcome-priority control raised `UnavailableError` for a write previously read and cut, rejecting the required uncertainty guarantee. [Live quorum-loss metrics](../laptop-2026-12-07/fault-live-observations.jsonl), [connected-handle cases](../laptop-2026-12-07/updated-wire-fixed-observations.jsonl), [matched altered build](../laptop-2026-12-07/control-last-write-outcome.txt).
- Outstanding: none
- Performance: Two-voter loss returned after 10.015 s. All-refused live returned in 0.9 ms. Updated two-test wire subset completed in 12.00 s under a 40 s cap.
