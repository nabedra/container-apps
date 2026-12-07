# EDGE-029 Manual scale of an autoscaled pod is clamped

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: PASS
- Source: [`scale` in blueprint.rs](../../../../../daemon/src/state/blueprint.rs#L976), [`autoscale` in mod.rs](../../../../../daemon/src/scaling/mod.rs#L106), [`push_metric` in admin.rs](../../../../../daemon/src/api/admin.rs#L1564).
- Verification: A capable Raft cohort clamps against the policy at the applied log position and persists the cooldown for changed replicas. The 20-seed test passed 10→5, 0→2 and 3→3, then 3→4 at the first eligible decision. Policy replacement, unchanged policy and history, and leader failover also passed. Both hosted suites caught the unclamped commit in the dedicated control. A mixed cohort uses the compatible legacy scale command with a best-effort clamp on patched leaders until negotiation completes. [Paired run](https://github.com/nabedra/container-apps/actions/runs/47724508502/job/146319533133) [Repeat paired steps](https://github.com/nabedra/container-apps/actions/runs/47729432029/job/146335175510)
- Performance: The simulated production decision remained idle at 59,999 ms and allowed the demand change at 60,000 ms. Time is relative to the committed scale timestamp.
- Verification (2026-12-07 final core follow-up): Installed SDK scale/status returned 5, 2 and 3 for requests 10, 0 and 3, with identical policy and metric q=12 recorded. The 20-seed stock test confirmed the 60 s cooldown and the matching hosted negative control caught an unclamped count of 10. Measured scope 0.858 s. None for the declared scale, metric, status and cooldown criteria. [Saved local witness](../laptop-followup/core-salvaged-EDGE-029-installed-sdk-2.json)
- Outstanding: none
- Compatibility follow-up: A mixed-binary rolling deployment is a separate release check. The seeded test exercised a legacy capability fallback without installing older binaries.
