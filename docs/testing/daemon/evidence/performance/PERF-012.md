# PERF-012 — Scale from 1 to 50 replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Scale updates desired count; scheduling and runtime converge new placements subject to resources and readiness. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: Live step 5 scales 2→3→2. The first hosted driver completed all seven 1→50→1 measurements using HTTP readiness. Median was 9.825126 s, min 8.082928 s and max 31.238641 s. The max exceeded 30 s once. Docker emitted 35 image pull events. A verified cached-only population is still needed. [Scale job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041241)
- Performance: From success to 50th Ready ≤20 s median/30 s max and ≤1.25x k3s median.
- Verified cached run: Every timed repetition started with one Ready replica, the pinned image on all three hosts and verified room for 25 more instances per host. The fixture used the actual `nca pod scale` command, a 1 s HTTP probe, the committed Ready watch and zero runtime image pulls. Median/min/max were 9.368703/8.758553/39.305018 s. The maximum missed 30 s. The k3s comparison stopped on a premature check for the Traefik Deployment after node readiness. [Cached scale job](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172985)
- Outstanding: The absolute maximum failed. Per-instance placement/write and runtime timestamps are being collected through a bounded diagnostic before attributing the long tail. Matched k3s comparison remains open. [Final scoped attempt](https://github.com/nabedra/container-apps/actions/runs/47733138373)
