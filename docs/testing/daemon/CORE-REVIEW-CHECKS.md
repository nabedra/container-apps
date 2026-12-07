# Daemon core review checks

The core scope covers 213 guarantees in correctness, coordination, concurrency, idempotency and edge cases. Each record links its code paths, related verification and specific outstanding acceptance conditions. Independent historical design evidence remains attached to its record.

The hosted baseline ran T1–T4, T6–T7 and focused CAS, cron replay, forwarding, peer view/admission and network policy tests. Its result gives partial implementation evidence for individual rows where assertions match. [Daemon core baseline](https://github.com/nabedra/container-apps/actions/runs/47717957435)

The boundary suite targets numeric pagination and token admission. The same test binary runs against the original handlers and must fail at the asserted input. The original handler control checks its specific assertion so compilation errors and unrelated failures cannot count as a caught regression. [Boundary controls](https://github.com/nabedra/container-apps/actions/runs/47718284815)

The scoped token replay test and original-handler control passed for admin, read and join tokens. The name, ordinal, payload and environment checks extend the same harness. [Token replay control](https://github.com/nabedra/container-apps/actions/runs/47719868232) [Extended admin boundary run](https://github.com/nabedra/container-apps/actions/runs/47720390243)

The scoped pagination run passed fixed cross-ingress continuation and sparse filtering. Its unbound-token and early-end controls failed at the expected assertions. The accepted formal scope exhausted its state space and the corrected witnesses passed. Unpatched listeners still use their original cursor format. [Hosted API and controls](https://github.com/nabedra/container-apps/actions/runs/47729432029/job/146335175510) [Formal witnesses](https://github.com/nabedra/container-apps/actions/runs/47726298889/job/146325348429) [Pagination plan](../../../plans/review-admin-pagination.md)

The fresh Ubuntu install verified active and enabled systemd service, uninitialized CLI and zero managed containers within 607 ms. The disabled-unit control reached the enable check. The installed daemon also initialized one voter, applied a blueprint, scaled, wrote a backup and returned the expected local socket errors. [Native acceptance](https://github.com/nabedra/container-apps/actions/runs/47742190093/job/146375698582) [Native control](https://github.com/nabedra/container-apps/actions/runs/47742190093/job/146375698623)

The next broad run covers seeded TLS errors, concurrent enrollment and the new job ID replay checks. The latter issues concurrent keyed job and manual cron requests on three voters, checks durable run state and counted starts through leader replacement, and exercises conflicting use of a key. [Hosted acceptance](https://github.com/nabedra/container-apps/actions/runs/47743205931)

| Group | Covered by existing hosted checks | Priority fixture for the remaining criteria |
|---|---|---|
| Cluster, Raft and machine lifecycle | Enrollment, membership fault and selected forwarding behavior in T1, T2 and forwarding integration | Delayed apply and immediate read across the seven endpoints, sticky relay under membership changes, repeated leave with real Docker, exact consensus and stale leader histories |
| Blueprint, admin and idempotency | Revision CAS, basic rollback, no-op apply, selected retention and input boundaries | Every resource/route pagination walk and replay identity, malformed blueprint twins and legacy name compatibility, live CLI/SDK body comparisons |
| Workload, placement and machine reconciliation | Placement capacity and isolation, Ready/failed transitions, image and update traces using the behavioral runtime | Recorded real allocation transitions under stale placement, controlled probe clocks, live ingress and immutable storage marker checks |
| Jobs, crons and events | Job retries and cancellation, all cron policies, selected ordering and cron replay controls | Calendar boundary clock plus real Docker attempts, durable event producers and exact cursors, complete event pagination and ten-minute stream idle window |
| Networking, volumes and observability | Policy materialization and selected live deploy, DNS, route and persistent-volume operations | Packet capture at MTU, exact route backend and TLS cases, live resize plus space/marker checks, runtime metrics and log framing under the exact sizes |
| Scaling and capacity | Pending placement and one shortage in T3 | Real timer/autoscale bounds, mixed-metric series, capacity request transition and webhook provisioning idempotency |
