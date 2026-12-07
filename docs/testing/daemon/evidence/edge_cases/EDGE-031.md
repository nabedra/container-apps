# EDGE-031 Restore from a damaged backup refused

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`restore_into` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L996), [`init` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L259).
- Verification: Restore reads SQLite data, required schema and keys after copying to the requested file. The shown restore validation has no whole-file authenticity or version check.
- Performance: N/A. The criterion has no performance or capacity threshold.
- Outstanding: Run the seeded truncation and byte-flip corpus, newer-version and invalid-format cases against a fresh VM, compare cleaned state/log paths and finish with the unmodified backup.
