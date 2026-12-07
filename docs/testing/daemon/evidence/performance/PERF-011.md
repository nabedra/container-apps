# PERF-011 — Pod startup latency with a cached image

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Cached image path is selected by digest. Ready publication follows runtime start and readiness policy. [machine/reconciler.rs](../../../../../daemon/src/machine/reconciler.rs)
- Verification: Live step 2 proves deployment and Ready. Hosted review driver launched five warmups and 70 measured cached creates of three replicas on 3 constrained machines. It uses the actual Ready event stream and checks cached image and Docker pull activity. [Startup job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041143)
- Performance: Cached start p50 ≤2 s/p99 ≤5 s, p99 ≤1.25x k3s.
- Outstanding: Hosted startup result pending. Matched k3s 1-server/2-agent deployment and 210 Running event samples still needed.
