# VPOD-005 portless worker readiness and health control

The original local binary `03b46798b211928bca16ec0e69415615ceefe785ab89a4ad32544f710a597ce1` reported a crash-looping worker's deployment ready at 3.066 s, while its pod API still showed starting. The retest used binary `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`, built from base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus 1.2.0 workspace changes. It exercised the local Docker controllers m2 and m4 and worker m3, using BusyBox manifest `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f`.

The service waited eight seconds before listening and remained unready while the HTTP check was pending. A follow-up traced its first passing HTTP probe from `nca-health`. The two stable portless deployments completed readiness at 11.611 and 12.626 s with the 10-second stability interval. Only the numeric-port service and the numeric-port probe control received `PORT`. The metrics-only app received `METRICS_PORT=9090` and returned the expected sample of 42 within two 15-second scrape intervals.

The worker exiting with code 42 after each one-second run reached terminal rollout failure at 11.094 s with three exits. It had zero ready deployment observations in the 630-second run. Individual pod reads reported the process ready while it was briefly up, and the generation stayed failed. The default TCP probe control stayed unready and reached terminal failure after the 10-minute deadline. The long observation completed its polling window and then hit a fixture assertion that counted Docker's embedded DNS sockets as workload listeners. The focused run inspected the blocked FIFO reader's descriptors and wait channel, found no process-owned socket, and observed readiness for 61.189 s. The same FIFO workload under the default TCP probe stayed unready.

Direct admin requests for a route, health path, and incoming grant returned HTTP 400 with `resources[0].routes`, `resources[0].health` and `resources[0].connects_to`, respectively. The worker's desired declaration and generation and the source declaration were preserved.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
helper=docs/testing/1.2.0/daemon/helpers/resource_management/live_pods.py
python3 "$helper" health
python3 "$helper" health-controls
VPOD_HEALTH_SECONDS=90 python3 "$helper" health
```

- [Original premature readiness regression](assets/VPOD-005/early-readiness-regression.jsonl)
- [630-second corrected candidate observation](assets/VPOD-005/fixed.jsonl)
- [Blocked worker, default TCP control and direct admin errors](assets/VPOD-005/guards.jsonl)
- [First passing HTTP probe and metrics scrape](assets/VPOD-005/probes.jsonl)
