# PERF-019 — Route serves a new image after update

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: New generation ready endpoints derive from committed rollout and view state; Caddy applies a new endpoint list. [proxy/mod.rs](../../../../../daemon/src/proxy/mod.rs)
- Verification: Live step 5 rolls to another nginx tag and later confirms readiness, without body-marker first/last timing. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: New digest first ≤6 s median/10 s max, old digest last ≤20/30 s; both medians ≤1.5x k3s.
- Outstanding: Seven alternating digest runs, 50 rps ingress traces with pre-fault 10 s both old backends and comparator Ingress rollout.
