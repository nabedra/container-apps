# PERF-012 — Scale from 1 to 50 replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Scale updates desired count; scheduling and runtime converge new placements subject to resources and readiness. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: Live step 5 scales 2→3→2. The first hosted driver completed all seven 1→50→1 measurements using HTTP readiness. Median was 9.825126 s, min 8.082928 s and max 31.238641 s. The max exceeded 30 s once. Docker emitted 35 image pull events. A verified cached-only population is still needed. [Scale job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041241)
- Performance: From success to 50th Ready ≤20 s median/30 s max and ≤1.25x k3s median.
- Verified cached run: Every timed repetition started with one Ready replica, the pinned image on all three hosts and verified room for 25 more instances per host. The fixture used the actual `nca pod scale` command, a 1 s HTTP probe, the committed Ready watch and zero runtime image pulls. Median/min/max were 9.368703/8.758553/39.305018 s. The maximum missed 30 s. The k3s comparison stopped on a premature check for the Traefik Deployment after node readiness. [Cached scale job](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172985)
- The later zero-pull matched run at `e5d36ab` measured nca min/median/max 6.949571/7.934505/11.635150 s and k3s 4.487864/5.340703/5.700573 s. All nca times met the absolute bound. The median ratio was 1.485667× against ≤1.25×. CLI round trips took 36–41 ms and all 49 allocations committed together 0.064–1.018 s after send. Last Docker starts were 5.761–7.049 s after send and Ready delivery lag from the committed timestamp was at most 15.3 ms. Six trials had a maximum per-instance Docker-start-to-Ready gap of 1.456–1.506 s. In the slowest traced trial all containers started by 6.234 s, but two on m3 delayed Ready by about 10 s, up to 10.2774 s. The retained journal had no matching leader or backoff entries. [Matched scale and traces](https://github.com/nabedra/container-apps/actions/runs/47733138373/job/146346914706)
- Outstanding: Absolute maximum and paired median ratio have failed on separate valid runs. The 39.305018 s earlier outlier has no per-instance trace. The traced result locates a shorter delayed Ready case and the typical serialized-runtime work, but does not establish a cause for the original outlier.
