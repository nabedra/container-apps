# Daemon core review checks

The core scope covers 213 guarantees in correctness, coordination, concurrency, idempotency and edge cases. Each record links its code paths, related verification and specific outstanding acceptance conditions. Independent historical design evidence remains attached to its record.

The hosted baseline ran T1–T4, T6–T7 and focused CAS, cron replay, forwarding, peer view/admission and network policy tests. Its result gives partial implementation evidence for individual rows where assertions match. [Daemon core baseline](https://github.com/nabedra/container-apps/actions/runs/47717957435)

The boundary suite targets numeric pagination and token admission. The same test binary runs against the original handlers and must fail at the asserted input. The original handler control checks its specific assertion so compilation errors and unrelated failures cannot count as a caught regression. [Boundary controls](https://github.com/nabedra/container-apps/actions/runs/47718284815)

The scoped token replay test and original-handler control passed for admin, read and join tokens. The name, ordinal, payload and environment checks extend the same harness. [Token replay control](https://github.com/nabedra/container-apps/actions/runs/47719868232) [Extended admin boundary run](https://github.com/nabedra/container-apps/actions/runs/47720390243)

The dedicated pagination plan covers signed continuation provenance, exact list slices, event cursor precedence, sparse filtering and rollout activation. Its formal and mixed-version verification remains pending. [Admin pagination plan](../../../plans/review-admin-pagination.md)

| Group | Covered by existing hosted checks | Priority fixture for the remaining criteria |
|---|---|---|
| Cluster, Raft and machine lifecycle | Enrollment, membership fault and selected forwarding behavior in T1, T2 and forwarding integration | Delayed apply and immediate read across the seven endpoints, sticky relay under membership changes, repeated leave with real Docker, exact consensus and stale leader histories |
| Blueprint, admin and idempotency | Revision CAS, basic rollback, no-op apply, selected retention and input boundaries | Every resource/route pagination walk and replay identity, malformed blueprint twins and legacy name compatibility, live CLI/SDK body comparisons |
| Workload, placement and machine reconciliation | Placement capacity and isolation, Ready/failed transitions, image and update traces using the behavioral runtime | Recorded real allocation transitions under stale placement, controlled probe clocks, live ingress and immutable storage marker checks |
| Jobs, crons and events | Job retries and cancellation, all cron policies, selected ordering and cron replay controls | Calendar boundary clock plus real Docker attempts, durable event producers and exact cursors, complete event pagination and ten-minute stream idle window |
| Networking, volumes and observability | Policy materialization and selected live deploy, DNS, route and persistent-volume operations | Packet capture at MTU, exact route backend and TLS cases, live resize plus space/marker checks, runtime metrics and log framing under the exact sizes |
| Scaling and capacity | Pending placement and one shortage in T3 | Real timer/autoscale bounds, mixed-metric series, capacity request transition and webhook provisioning idempotency |
