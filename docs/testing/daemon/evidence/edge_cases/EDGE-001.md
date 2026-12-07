# EDGE-001 One-machine cluster needs no second machine

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`init` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L259), [`membership` in mod.rs](../../../../../daemon/src/raft/mod.rs#L809), [`status` in admin.rs](../../../../../daemon/src/api/admin.rs#L886).
- Verification: Native systemd and Docker hosted fixture at 9c0c0ee initialized one voter and issued a dependent-pod blueprint with a route and persistent volume, a scale, and a backup. The service reported the same single voter between operations and wrote a nonempty backup. [Native acceptance](https://github.com/nabedra/container-apps/actions/runs/47742190093/job/146375698582) A local one-machine run confirmed apply, scale, secret write, persistent mount and backup against stock daemon SHA-256 b07d01847. The commands took 0.290, 1.422, 0.383 and 0.412 seconds and eventual Ready was observed. The initial fixture entrypoint error was corrected before the measured run. [Laptop log](../laptop-2026-12-07/edge-stock.jsonl).
- Performance: Apply, scale and backup commands completed in 17, 14 and 19 ms respectively. The 120-second Ready deadline needs an actual workload observation.
- Outstanding: Measure the full rollout and surge sequence, ingress response, exact cron and webhook witnesses, and the two-acknowledgement negative control.
