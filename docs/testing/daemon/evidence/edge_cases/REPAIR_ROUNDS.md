# Edge case repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| EDGE-008 Zero page limits were silently accepted | 1 | Reject malformed or zero limits and cap large positive integers in the shared parser. | Fixed and original-handler steps both behaved as expected. Cross-list and cross-cluster continuation provenance remains open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47718284815) |
| EDGE-011 Resource admission accepted names outside the DNS grammar | 1 | Reject invalid characters and ordinal lengths on write admission. Make planning detect duplicates and retain the prior replicated grammar for existing logs. | Hosted three-voter compatibility and name tests started. Live DNS and the duplicate-wins control remain open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47720390243) |
| EDGE-014 Admin body and environment entry limits | 1 | Enforce the 4 MiB admin body cap and complete Linux environment entry size on admission. Keep existing peer and Raft limits. | Hosted exact-byte and original-handler control started. Live environment and its negative control remain open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47720390243) |
| EDGE-025 Zero-use and zero-duration tokens could be issued | 1 | Validate the count and TTL before generating a credential. Use checked duration arithmetic. | Three-voter API checks and the original-handler control behaved as expected. The one-machine CLI observation remains open. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47718284815) |
| EDGE-029 Manual scaling bypassed the committed autoscaling policy | 1 | A capable Raft cohort applies a versioned scale command against the policy at the committed log position. A successful changed scale stores its leader-stamped cooldown time. | Prepared a 20-seed three-voter simulated-clock check and outside-bounds control. Mixed-version rolling upgrade keeps the legacy command until capability has been confirmed. |

Numeric limits and token admission are in commit `913d742`. Naming and payload bounds are in `11864e9`.
