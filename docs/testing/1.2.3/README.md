# What 1.2.3 does to earlier records

1.2.3 removes the price sheet, the cost computation and the usage query, and replaces them with a usage webhook, label quotas and network byte metering ([plan](../../../plans/1.2.3/README.md)). The earlier rubric files are not edited. This table says how each earlier record that touches usage, prices or costs is read from 1.2.3 on. A verdict recorded for one of them on 1.2.2 describes 1.2.2 and stays where it is.

The six records of 1.2.3 are in [daemon/STATUS.md](daemon/STATUS.md).

| Earlier record | From 1.2.3 | Reason |
|---|---|---|
| COR-319 Reserved usage equals placement-to-stop time | Replaced by VUSE-001 | Same guarantee, observed in the delivered records instead of `usage.query`. |
| COR-320 A label change starts a new row | Replaced by VUSE-001 | Same guarantee for records. The `label:<key>` grouping and the `labels=` filter are retired with the query. |
| COR-321 Volumes are charged for as long as they exist | Replaced by VUSE-001 | Same guarantee for volume records. |
| EDGE-307 A settle that crosses 00:00 UTC is split | Replaced by VUSE-003 | The split is observed in the records. `daily=True` is retired with the query. |
| FT-306 A leader failover loses no committed usage | Replaced by VUSE-002 | Observed at the receiver after leader kills. |
| IDM-303 Duplicate, retried and out-of-order worker reports never double count | Replaced by VUSE-002 | The report protocol is unchanged; the totals are observed at the receiver. |
| FT-307 A killed worker loses at most one settle interval of used usage | Stays, read through the records | The settle interval is `every` while a `UsageWebhook` is deployed. Observe the delivered records instead of `usage.query`. |
| REC-301 Every controller holds the same usage rows | RETIRED | The controllers keep no usage history. A restored cluster discards the usage of its backup (VUSE-003). |
| RES-304 Usage rows older than the retention are deleted | RETIRED | There is no retention: rows are deleted once delivered (VUSE-003). |
| COR-322, COR-323, COR-324, EDGE-308, EDGE-309 (price sheets, costs, money) | RETIRED | Prices and costs are removed (VDEL-002). The receiver prices. |
| COR-325 Idle capacity rows reconcile to machine capacity | RETIRED | Machine records carry capacity; idle capacity is the receiver's subtraction. |
| PYCOR-030, PYCOR-031 (`usage.costs`), PYCOR-040 (`usage.query`) | RETIRED | The calls are removed (VDEL-002). |
| PYCOR-027, the `PriceSheet` part | RETIRED | `PriceSheet` is removed. The other declarations of the record stay. |
| VPOD-004, the reserved-usage sentences | Read through the records | Reserved usage is observed in the delivered records. The scaling sentences are unchanged. |
| PYCOR-005, PYCOR-007, PYCOR-008, PYCOR-012, PYCOR-023, PYCMP-007, PYV-001 (public surface) | Stay, read on the 1.2.3 surface | `PriceSheet`, `Price` and `CostRow` leave. `UsageWebhook`, `UsageBatch`, `UsageRecord`, `UsageStatus`, `Quota` and `Held` arrive. |
| VRUN-001, COR-127 | Unchanged | `JobRun.usage` and live metrics are not touched. |

The six 1.2.3 records observe usage in the batches a receiver gets, never in a query. A check written for an earlier record that calls `/v3/usage`, `/v3/usage:costs` or `/v3/prices` no longer runs on 1.2.3.
