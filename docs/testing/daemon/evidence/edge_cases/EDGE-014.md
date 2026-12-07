# EDGE-014 Size limits enforced at the boundary

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`read_body` in http.rs](../../../../../daemon/src/api/http.rs#L344), [`ADMIN_BODY_LIMIT` in http.rs](../../../../../daemon/src/api/http.rs#L22), [`container_spec` in reconciler.rs](../../../../../daemon/src/machine/reconciler.rs#L275).
- Verification: Round one reduces the admin body ceiling from 8 MiB to 4 MiB and retains the distinct peer and Raft ceilings. App, pod and job admission separately checks each environment entry including the key, equals sign and terminating byte. The hosted fixed and original-handler checks confirmed the exact wire byte lengths and unchanged revision, blueprint and events on rejection. [Integration cases](../../../../../daemon/tests/review_admin_boundaries.rs) [Hosted regression](https://github.com/nabedra/container-apps/actions/runs/47720390243/job/146306462371)
- Verification (2026-12-07): Three laptop machine containers applied a 4,194,304-byte blueprint and rejected 4,194,305 bytes with `invalid` and an unchanged revision. A separate live workload carried a 131,072-byte environment entry, including name and terminator, into its process. The comparison matched the original multibyte value, and adding one encoded byte returned `invalid` with a server request ID and preserved the revision and blueprint. [Installed-client boundary measurements](../laptop-2026-12-07/edge-admin-boundaries.jsonl).
- Performance: The exact 4 MiB live apply took 0.406 s. The one-byte oversized request returned in 14.9 ms. The byte thresholds are input conditions.
- Outstanding: Archive matching process/input SHA-256 digests, explicit generation and `pod.failed` event observations, resource PUT and CLI boundary cases, and the matched daemon environment-length negative control.
