# Lifecycle and one-shot webhook repair rounds

| Round | Scope | Observed result |
| --- | --- | --- |
| 1 | COR-112 test history and wire behavior, COR-105 local daemon events | On b3efca9, the 20 seeded one-shot scenarios passed. The previous missing-history behavior and append-event control each failed on their intended assertion. The lifecycle test was blocked by the broad formatting gate. The live fleet initialized and joined three voters before an invalid shell argument stopped certificate setup. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47723937512) |
| 2 | Hosted fixture and scoped formatting | On 144469f, the daemon lifecycle tests, the 20 seeded webhook cases, and both controls passed. The live fleet verified graceful stop and restart, then failed the HTTPS CLI text assertion before recording the structured status. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47730109924) |
| 3 | Live HTTPS result and trust diagnostics | On f5ef058, the daemon container verified HTTPS health with the fixture CA. The CLI JSON returned status null, ok false and error class response_body. The live expected HTTP 200 result remains an observed failure at the three-round cap. The exact cause was not established. [Hosted run](https://github.com/nabedra/container-apps/actions/runs/47731467908) |
