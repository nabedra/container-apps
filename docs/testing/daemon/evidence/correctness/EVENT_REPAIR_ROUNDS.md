# Lifecycle and one-shot webhook repair rounds

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 test history and wire behavior, COR-105 local daemon events | On b3efca9, the 20 seeded one-shot scenarios passed. The previous missing-history behavior and append-event control each failed on their intended assertion. The lifecycle test was blocked by the broad formatting gate. The live fleet initialized and joined three voters before an invalid shell argument stopped certificate setup. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47723937512) |
| 2 | Hosted fixture and scoped formatting | On 144469f, the daemon lifecycle tests, the 20 seeded webhook cases, and both controls passed. The live fleet verified graceful stop and restart, then failed the HTTPS CLI text assertion before recording the structured status. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47730109924) |
| 3 | Live HTTPS result and trust diagnostics | Verify HTTPS health from the daemon container, check the CLI JSON status and the independent text output, then compare the receipt and delivery record for each name. Report a fixed error category on failure. Hosted verification is pending. |
