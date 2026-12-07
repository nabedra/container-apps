# Coordination repair rounds

| Defect | Round | Change | Outcome |
|---|---:|---|---|
| COO-005 Relay preferences used a process-wide address index | 1 | Record an actual voter address per local member and preserve it across address order changes. Reselect after failure or when the latest known list omits the address. | Prepared a seven-node targeted regression and a hosted index-order negative control. The full delayed-apply and live write/read matrices remain open. |
