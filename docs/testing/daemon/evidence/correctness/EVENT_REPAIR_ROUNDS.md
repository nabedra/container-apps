# Lifecycle and one-shot webhook repair rounds

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 test history and wire behavior, COR-105 local daemon events | On b3efca9, the 20 seeded one-shot scenarios passed. The previous missing-history behavior and append-event control each failed on their intended assertion. The lifecycle test was blocked by the broad formatting gate. The live fleet initialized and joined three voters before an invalid shell argument stopped certificate setup. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47723937512) |
| 2 | Hosted fixture and scoped formatting | Corrected the shell arguments for the TLS fixture, CLI and SQLite checks, removed stray Cargo filter arguments, and limited the formatting prerequisite to the event files. Hosted verification is pending. |
