# VLIFE-001 app activation

The controlled-clock fixture passed all baseline assertions on three voting controllers. The app held three unplaced replicas from 09:30 UTC until the first executed at 10:00, with the remaining replicas reporting running at 10:01 and 10:02. Each caught-up controller recorded 10:00 as the start and 12:00 as the deadline. The values survived a crashed process and replacement, image rollout, repeated deploy and start, a new leader term and restart of the former leader.

An external metric drove a separate app to zero replicas, back to three, and down to zero through expiry. Its original 10:00 and 12:00 clock survived both scale-downs. The fixed-scale and zero-replica activations each committed one stop at 12:00 UTC, observed after 761 ms and 728 ms of a 1 s timer interval. Explicit start of the expired zero-replica app produced a new activation with first execution at 12:01 and a 14:01 deadline under the declared two-hour default. The unlimited app ran from 10:00 to 13:00 simulated UTC with null effective duration and deadline.

The negative control set the start time on deployment in an isolated source copy. The pending-time assertion failed with a 09:30 UTC first execution where it required null.

- [Fixture and reproduction commands](../../helpers/lifecycle/README.md)
- [Baseline clock, controller, placement and process traces](assets/VLIFE-001/clock-baseline.jsonl)
- [Negative-control trace](assets/VLIFE-001/clock-controls.jsonl)
- [Build and environment provenance](assets/VLIFE-001/clock-provenance.txt)

## Earlier Docker smoke

On 2026-12-12, the WSL Docker fixture ran three voting controllers and one worker with the local `1.2.0` candidate based on `9b8f5b2`, binary SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`. A worker-style app on one slot reached ready through its first execution. The follower's v3 TLS read returned UTC `started_at` and an `expires_at` exactly four minutes later. A no-op deploy preserved that first timestamp, the pod ID and generation. After runtime expiry, an explicit start set a new first-running timestamp and restored the declared four-minute deadline.

- [Smoke command and environment](../../helpers/shared/README.md)
- [SDK smoke](../../helpers/shared/v3_smoke.py)
- [Raw results](assets/VLIFE-001/smoke.jsonl)
