# PERF-011 — Pod startup latency with a cached image

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Cached image path is selected by digest. Ready publication follows runtime start and readiness policy. [machine/reconciler.rs](../../../../../daemon/src/machine/reconciler.rs)
- Verification: Live step 2 proves deployment and Ready. The first hosted startup driver collected 210 Ready arrivals after five warm-ups. p50 was 2.365151 s and p99 was 3.451666 s (min 1.495274 s, max 3.478467 s). Its p50 missed 2 s and its p99 met 5 s. Docker emitted 78 image pull events across the three machines. The measurements include the image-resolution/pull path and leave the cached-only verdict UNVERIFIED. [Startup job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041143)
- Performance: Cached start p50 ≤2 s/p99 ≤5 s, p99 ≤1.25x k3s.
- Hosted digest-pinned repeat: All 210 Ready arrivals passed the absolute limits with p50/p99 1.877653/2.494785 s and no image-pull events on any node after pre-warm. The matched k3s cluster formed with one server plus two agents. The add-on readiness check raced creation of the Traefik Deployment. [Cached repeat](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172968)
- The matched run at `e5d36ab` obtained all 210 samples per product. From each HTTP success to Ready/Running watch delivery, nca min/p50/p99/max were 0.817507/1.151991/2.413303/2.484426 s, with zero observed Docker pulls; k3s was 0.755625/0.910059/2.957868/2.964249 s using the same preloaded digest. The p99 ratio 0.815893× met 1.25× and nca met both absolute gates. [Matched startup](https://github.com/nabedra/container-apps/actions/runs/47733138373/job/146346914646)
- Outstanding: The exact comparator requires cached-only startup evidence. The run retained pinned-image inspection and `IfNotPresent`, but no k3s Events, containerd journal or registry request counters from the timed startup window. The scoped comparison exhausted its three preparations.
