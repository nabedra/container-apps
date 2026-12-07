# PERF-011 — Pod startup latency with a cached image

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Cached image path is selected by digest. Ready publication follows runtime start and readiness policy. [machine/reconciler.rs](../../../../../daemon/src/machine/reconciler.rs)
- Verification: Live step 2 proves deployment and Ready. The first hosted startup driver collected 210 Ready arrivals after five warm-ups. p50 was 2.365151 s and p99 was 3.451666 s (min 1.495274 s, max 3.478467 s). Its p50 missed 2 s and its p99 met 5 s. Docker emitted 78 image pull events across the three machines. The measurements include the image-resolution/pull path and leave the cached-only verdict UNVERIFIED. [Startup job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041143)
- Performance: Cached start p50 ≤2 s/p99 ≤5 s, p99 ≤1.25x k3s.
- Hosted digest-pinned repeat: All 210 Ready arrivals passed the absolute limits with p50/p99 1.877653/2.494785 s and no image-pull events on any node after pre-warm. The matched k3s cluster formed with one server plus two agents. The add-on readiness check raced creation of the Traefik Deployment. [Cached repeat](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172968)
- Outstanding: Matched k3s 1-server/2-agent measurement with 210 Running event samples. Startup permits the same immutable image on both products; rollout retains the separate mutable-tag path. [Final scoped attempt](https://github.com/nabedra/container-apps/actions/runs/47733138373)
