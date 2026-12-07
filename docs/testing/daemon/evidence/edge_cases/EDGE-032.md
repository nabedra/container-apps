# EDGE-032 Very long log lines delivered intact

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`instance_logs` in admin.rs](../../../../../daemon/src/api/admin.rs#L2101), [`peer_call` in admin.rs](../../../../../daemon/src/api/admin.rs#L2187), [`Docker` in docker.rs](../../../../../daemon/src/docker.rs#L37), [`pod` in mod.rs](../../../../../daemon/src/cli/mod.rs#L1003).
- Verification: Logs stream through Docker and peer forwarding; output chunk shape and invalid-byte behavior depend on demultiplexing and terminal transport handling.
- Performance: No full 1 MiB and 2 MiB line, 16 KiB chunk and 10,000-line live trace.
- Verification (2026-12-07 final core follow-up): A Docker-side reference and finite reads through the owner and another voter each returned 180001 bytes with identical SHA-256. Measured scope 3.637 s. All length boundaries, splitting, no-newline data, invalid UTF-8 bytes and follow equivalence. [Saved local witness](../laptop-followup/core-salvaged-EDGE-032-attempt-2.ndjson)
- Outstanding: Compare exact content hashes for follow and nonfollow reads with invalid bytes and unterminated lines and verify the required output chunk caps.
