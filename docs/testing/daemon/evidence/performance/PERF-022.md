# PERF-022 — Event to webhook delivery latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: PASS
- Source: Dispatcher authorizes a batch from committed cursor state and completes via receiver response, with event timestamp set by committing leader. [webhooks/cluster.rs](../../../../../daemon/src/webhooks/cluster.rs)
- Verification: Three real voters with 4 CPUs and 4 GiB each and a fourth host-clock receiver. After 20 warmups per mode, each of 300 alternating blueprints was applied at 2/s with checked 200 and revision. Both immediate and delayed receivers answered 200 for each of the 300 measured events, delivered exactly once in consecutive cursor order. Arrival was measured against the committed leader timestamp. [Webhook job at 5f183d4](https://github.com/nabedra/container-apps/actions/runs/47725175594/job/146321664094)
- Performance: Immediate p50/p99 21.290/24.373 ms, min/max 20.104/25.837 ms. The receiver delayed each 200 by 2 s in the matched control, causing serial queue buildup. Delayed arrival p50/p99 224.706/446.341 s, min/max 0.060/450.862 s. Both thresholds and the negative control held.
- Outstanding: none
