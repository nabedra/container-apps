# PYFT-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#Transport._exchange/_drop`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Idle socket preflight uses zero-wait select and discards a socket when the peer has signaled closure. Retains reuse on a currently healthy connection. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: 100 alternating logged calls across the three closure/reset behaviors with six-second idle, twenty real daemon restarts and stale-reuse mutation.
- Performance: Six-second idle sequence and 35 s per restart recovery unmeasured.
