# PERF-011 — Pod startup latency with a cached image

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Cached image path is selected by digest. Ready publication follows runtime start and readiness policy. [machine/reconciler.rs](../../../../../daemon/src/machine/reconciler.rs)
- Verification: Live step 2 proves deployment and Ready. The first hosted startup driver collected 210 Ready arrivals after five warm-ups. p50 was 2.365151 s and p99 was 3.451666 s (min 1.495274 s, max 3.478467 s). Its p50 missed 2 s and its p99 met 5 s. Docker emitted 78 image pull events across the three machines. The measurements include the image-resolution/pull path and leave the cached-only verdict UNVERIFIED. [Startup job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041143) Laptop follow-up: Three cached creates captured nine real Ready events and returned to zero Docker allocations. All three engines recorded zero image-pull events. Full 210-sample cohorts and k3s remain open. [Measured trace](../laptop-followup/assets/PERF-011-direct-2026-12-07T105640.967-0000.json)
- Performance: Cached start p50 ≤2 s/p99 ≤5 s, p99 ≤1.25x k3s.
- Hosted digest-pinned repeat: All 210 Ready arrivals passed the absolute limits with p50/p99 1.877653/2.494785 s and no image-pull events on any node after pre-warm. The matched k3s cluster formed with one server plus two agents. The add-on readiness check raced creation of the Traefik Deployment. [Cached repeat](https://github.com/nabedra/container-apps/actions/runs/47731018033/job/146340172968)
- The matched run at `e5d36ab` obtained all 210 samples per product. From each HTTP success to Ready/Running watch delivery, nca min/p50/p99/max were 0.817507/1.151991/2.413303/2.484426 s, with zero observed Docker pulls; k3s was 0.755625/0.910059/2.957868/2.964249 s using the same preloaded digest. The p99 ratio 0.815893× met 1.25× and nca met both absolute gates. [Matched startup](https://github.com/nabedra/container-apps/actions/runs/47733138373/job/146346914646)
- Outstanding: The eligible laptop cohort exceeds the strict paired p99 ceiling. Its absolute gates and provisional paired gate pass.

## Isolated laptop comparison

The clean daemon `f510c3d5a2e4` and k3s `v1.33.6+k3s1` ran sequentially in fresh three-machine fleets. Each machine had 4 CPUs and 4 GiB. Both products used the same immutable nginx manifest and config digest. They each completed five warm-ups and 70 measured repetitions of three replicas, waiting for the fixture to disappear before starting the next one.

| Product | Samples | Minimum | p50 | p99 | Maximum |
| --- | ---: | ---: | ---: | ---: | ---: |
| Nca | 210 | 0.428667 s | 1.518856 s | 2.388624 s | 2.409883 s |
| k3s | 210 | 0.746328 s | 1.312671 s | 1.494563 s | 1.512198 s |

Nca recorded zero Docker pulls across its three machines. The k3s driver independently inspected the cached content on all three nodes before and after each repetition and found zero Kubernetes pulling events across 225 pod UIDs. It kept the ordinary `IfNotPresent` policy. Nca's absolute p50 and p99 pass the strict gates. Its 1.598209× p99 ratio exceeds the strict 1.25× ceiling and passes the effective provisional 2.625× ceiling. The driver took 678.308 s within its 1,795 s watchdog. The overall attempt took 683.169 s with no detected unrelated workload. [Qualified result](../laptop-followup/assets/PERF-011-paired-attempt-2/result.json) · [Daemon samples](../laptop-followup/assets/PERF-011-paired-attempt-2/nca-samples.txt) · [k3s samples](../laptop-followup/assets/PERF-011-paired-attempt-2/k3s-samples.txt) · [Hardware and input hashes](../laptop-followup/assets/PERF-011-paired-attempt-2/provenance.txt)

Docker rejected the first bootstrap because an earlier SDK bridge already owned the proposed subnet. It ended before any product call. The qualifying preparation chose an unused subnet. [First setup outcome](../laptop-followup/assets/PERF-011-paired-attempt-1/result.json)
