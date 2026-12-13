# VRUN-005 responder families and controller capacity

On candidate SHA-256 `477451bd883872c998b0c7794bba20bf9d06ebec4f54340a5ca6451bf25cc679`, a three-family declaration reserved 0.3 CPU cores and 384 MiB on each controller. The worker's allocatable and responder reserve stayed the same. The registry saw one pinned-digest pull on each controller, an additional digest read on m2 during declaration resolution and zero pulls from the worker. A worker-idle event started a drain responder on m1. The attempt's cgroup reported `cpu.max = 10000 100000` and `memory.max = 134217728`.

While the drain ran, an ordinary app requesting the advertised m1 ordinary allocatable of 1.45 CPU cores and 2,120,640,103 bytes never placed. The equivalent ordinary fills on m2 and m3 and the fill with an attach slot left on m4 placed. The m1 placement emitted a committed capacity shortage after 30 seconds. The scheduler charged the live drain in its ordinary placement index after subtracting the responder reservation from allocatable.

On corrected executable SHA-256 `9a2cb985fd3fbb35aea1963c01608d19ffa37286b332a56d415fcbd8d9b2dfbb`, the drain host ran a manual job at its full ordinary CPU and memory allocatable. After the job finished, the ordinary app fills placed while the same drain was running. The attach-dependent app allocation closed the last 0.1-core/32 MiB opening. The provisioning responder already ran on a controller while the worker was full. The cached volume attach began 1.672 seconds after its committed eligibility event. Every machine reported zero ordinary CPU and memory available with all three families active, and no controller's ordinary allocatable changed from idle. The three cgroups each enforced a 0.1-core CPU cap and a 128 MiB memory cap. The registry saw no additional digest GET during dispatch. A larger responder declaration returned 409 with a 2,100 millicore shortfall.

The fixture sampled the same drain attempt as running for 600.186 seconds. Docker logged a single start and die for that container, 605.008 seconds apart. Provisioning started 2.026 seconds after its capacity event committed. The fixture removed its disk, apps, job declarations and labels.

The volume path measured a single run through the 256-second interval. At the default republication 600.823 seconds after the first event, the controller skipped the older run as obsolete and dispatched a run linked to the new notice. The two event rows retained the same volume and operation request IDs. The persistent provisioning path recorded 12 attempts on one run and shortage. Failure-to-next-dispatch intervals were 1.641, 2.600, 4.577, 8.844, 16.332, 32.895, 64.515, 128.657, 256.602, 300.473 and 300.268 seconds. All 11 met the expected interval plus a one-second dispatcher pass and an extra second of tolerance. The repeated notice admitted a queued run for the same shortage and dispatched zero attempts.

A timed-out volume attempt held its 0.1-core/128 MiB allocation while stopping. An update reduced the declared limits to 0.05 cores and 64 MiB while the old allocation remained. A second request queued without an attempt, and the pool retained the old amount. Ordinary allocatable reflected one debit. The smaller request allocated after release, 26.061 seconds after the stopping state was first observed, and ordinary allocatable recovered the 0.05 cores and 64 MiB difference on every controller.

For the ordinary-capacity control, a designated local webhook maintained storage coverage while an ordinary job observed the attach. The control had no attempt within the first ten seconds of observation and started after ordinary capacity was released, 13.068 seconds after the event was observed. For the serialized control, the ordinary event job queued the attach behind its running drain even with enough controller capacity for an extra attempt. The attach started after the drain was canceled, 12.225 seconds after the event was observed.

An interrupted control exposed a late failure after app removal on `9a2c`. Every voter retained the failed attach record with its machine and old operation. Adoption and disposal both returned 409. Corrected executable SHA-256 `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3` issued a new detach for the existing record. Acknowledging detach produced a retained disk, and acknowledging the separate delete made the ID return 404 on all three voters. A fresh attach failure delivered after app removal followed the same sequence.

On `3afa569c`, all three controllers logged an explicit `Unavailable` pre-pull warning when the fixture registry was stopped after image resolution. All warmed the pinned digest after the registry restarted. A controller join with 0.2 ordinary cores before responder reservation was refused with a 100 millicore shortfall and no machine registration. The normal later join reserved 0.3 cores and 384 MiB and fetched the pinned digest once. Increasing the pool while an ordinary app filled m1's advertised resources returned 409 with a 60 millicore shortfall, leaving the job declaration unchanged.

On `3afa569c`, seeds 11001–11020 each exercised two drain events, two provisioning events, successive create and resize on one volume, a retrying create on another volume, an obsolete queued create and a leader outage with all three families active. The fixture advanced the daemon clock across the idle and shortage grace periods. Docker measured 200 start-to-die intervals on its ordinary clock, with zero same-family or same-volume overlaps. All three voters agreed on the commit order of 140 first dispatches. Each obsolete queued create had zero attempts. The original operation and run IDs survived all 20 elections, and each retry used a different key. The old key's callback received 401 within 4–29 ms of observing the successor and left the volume unchanged. Cleanup restored the clocks, kept the registry running, and left three active voters and the original worker.

- [Live pool reproducer](../../helpers/jobs/VRUN-005/live-pool.py)
- [Pre-fix live trace](assets/VRUN-005/double-debit-live.jsonl)
- [Pre-fix placement and shortage events](assets/VRUN-005/double-debit-events.sql)
- [Corrected scheduler live trace](assets/VRUN-005/live-pool.jsonl)
- [Docker drain lifetime](assets/VRUN-005/drain-lifetime.jsonl)
- [Persistent retry helper](../../helpers/jobs/VRUN-005/persistent-retry.py)
- [Volume retry timings before republication](assets/VRUN-005/persistent-retry.jsonl)
- [Volume republication and run state](assets/VRUN-005/volume-repeat.jsonl)
- [Full provisioning retry timings](assets/VRUN-005/provision-retry.jsonl)
- [Provisioning republication and run state](assets/VRUN-005/provision-repeat.jsonl)
- [Held-release reproducer](../../helpers/jobs/VRUN-005/held-release.py)
- [Held-release pool and attempt trace](assets/VRUN-005/held-release.jsonl)
- [Ordinary-capacity control](assets/VRUN-005/control-ordinary.jsonl)
- [Serialized-family control](assets/VRUN-005/control-serial.jsonl)
- [Failed-attach lifecycle before correction](assets/VRUN-005/failed-attach-disposal.jsonl)
- [Recovered original failed attach](assets/VRUN-005/failed-attach-recovered.jsonl)
- [Fresh failed-attach regression](assets/VRUN-005/failed-attach-regression.jsonl)
- [Pre-pull, join, and occupied capacity helper](../../helpers/jobs/VRUN-005/prepull-joins.py)
- [Temporary Docker controller setup](../../helpers/jobs/VRUN-005/prepare-m5.sh)
- [Pre-pull recovery and join trace](assets/VRUN-005/prepull-joins.jsonl)
- [Seeded family and failover helper](../../helpers/jobs/VRUN-005/seeded-families.py)
- [First seeded trace](assets/VRUN-005/seeded-pilot.jsonl)
- [Remaining 19 seeded traces](assets/VRUN-005/seeded-families.jsonl)
- [Durable first-dispatch audit helper](../../helpers/jobs/VRUN-005/audit-seeds.py)
- [Commit audit and fixture handoff](assets/VRUN-005/seeded-audit.jsonl)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination:$suite/helpers/storage/VVOL-003
helper=$suite/helpers/jobs/VRUN-005
trace=$suite/evidence/jobs/assets/VRUN-005/live-pool.jsonl
python3 -B "$helper/live-pool.py" | tee "$trace"
python3 -B "$helper/live-pool.py" --verify-hold "$trace"
python3 -B "$helper/persistent-retry.py" --family provision
python3 -B "$helper/held-release.py"
python3 -B "$helper/live-pool.py" --control ordinary
python3 -B "$helper/live-pool.py" --control serial
python3 -B "$helper/live-pool.py" --late-attach-failure
python3 -B "$helper/prepull-joins.py"
export PYTHONPATH=$PYTHONPATH:$suite/helpers/jobs/VRUN-001:docs/testing/1.2.0/sdk/python/helpers
assets=$suite/evidence/jobs/assets/VRUN-005
python3 -B "$helper/seeded-families.py" --count 1 | tee "$assets/seeded-pilot.jsonl"
python3 -B "$helper/seeded-families.py" --seed 11002 --count 19 | tee "$assets/seeded-families.jsonl"
python3 -B "$helper/audit-seeds.py" "$assets/seeded-pilot.jsonl" "$assets/seeded-families.jsonl"
```
