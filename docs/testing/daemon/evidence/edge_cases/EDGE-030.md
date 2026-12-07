# EDGE-030 Restore onto existing state refused

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`init` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L259), [`restore_into` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L996), [`load_identity` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L86).
- Verification: Init refuses existing enrollment before writing a fresh state database. Restore then follows a file-copy and key installation path only for the fresh case.
- Performance: N/A. The criterion has no performance or capacity threshold.
- Outstanding: Try both backups on init and joined VMs, check TLS and state hashes, IDs and successful writes after every refusal, and run existing-state guard control.
