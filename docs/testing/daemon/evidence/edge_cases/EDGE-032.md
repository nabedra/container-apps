# EDGE-032 Very long log lines delivered intact

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`instance_logs` in admin.rs](../../../../../daemon/src/api/admin.rs#L2101), [`peer_call` in admin.rs](../../../../../daemon/src/api/admin.rs#L2187), [`Docker` in docker.rs](../../../../../daemon/src/docker.rs#L37), [`pod` in mod.rs](../../../../../daemon/src/cli/mod.rs#L1003).
- Verification: Logs stream through Docker and peer forwarding; output chunk shape and invalid-byte behavior depend on demultiplexing and terminal transport handling.
- Performance: No full 1 MiB and 2 MiB line, 16 KiB chunk and 10,000-line live trace.
- Outstanding: Compare exact content hashes for follow and nonfollow reads with invalid bytes and unterminated lines and verify the required output chunk caps.
