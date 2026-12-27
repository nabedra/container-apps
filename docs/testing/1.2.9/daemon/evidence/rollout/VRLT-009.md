# VRLT-009 — Each single zone can fail and return

**PASS** on 2026-12-26. The one authorized attempt with dedicated app copies completed all three losses and recoveries. All 9,000 outage GETs returned HTTP 200 on the first attempt. All three original disks recovered with their original data.

## Dedicated two-zone copies and three independent losses

Source `31b1e17b7fbe48037a90a73f47e8d13bbdca4001`, [binary SHA-256](assets/VRLT-009/pair-attempt/binary.sha256) `ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e`. All six cluster hosts matched that build. The fixture changed only the dormant AWS provisioner image digest at build time. There were zero capacity helper runs.

The bounded runner used seven on-demand `m7i.2xlarge` machines in us-east-1. For each loss, local firewall rules disconnected the zone's voting controller and ingress worker from all non-loopback traffic. Both machines kept running. Independent client m1 in A stayed outside the cluster and passed TLS through a health-checked TCP load balancer. Every cut covered the full sample, with packet drops and 37 blocked outbound probes on **each** cut host. Each zone recovered before the next exercise.

Before every cut, the primary app had nine ready replicas at 3/3/3 and the cluster had 3/3 votes. Three fresh copies of the same pinned stateless app each placed one replica in each surviving zone. The API and Docker agreed on all slots. Each of three certificate-verified routes served 1,000 GETs, exactly 500 per replica. All six temporary replicas were removed before the cut and the nine primary slots stayed ready. During each loss only the primary route received the measured traffic.

Each capacity and outage window scheduled 10 HTTPS GETs/s for 300 s. The limit was 2,997 of 3,000 within 5 s, including scheduling delay and at most one retry. All six windows had zero first failures, retries or final failures. Times below are maxima from scheduled start to completed response.

| Lost zone and hosts | Pair | Pair success | Pair max | Both disconnected | Outage success | Outage max | Deploy to ready |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A · us-east-1a · m4, m7 | B+C | 3,000/3,000 | 31.590 ms | 333.353 s | 3,000/3,000 | 36.672 ms | 11.106 s in C |
| B · us-east-1b · m2, m5 | A+C | 3,000/3,000 | 33.411 ms | 333.406 s | 3,000/3,000 | 34.969 ms | 11.049 s in C |
| C · us-east-1c · m3, m6 | A+B | 3,000/3,000 | 34.772 ms | 333.414 s | 3,000/3,000 | 36.153 ms | 11.103 s in B |

All three deploys completed on survivors within 120 s. Both survivors in each case served HTTPS and made successful signed regional STS calls from their own instance roles. The cluster initially retained its last healthy view. The table gives the first sample after both hosts disconnected that showed the lost zone excluded, 2/3 votes and degraded spread together. Recovery time starts when the returning worker again served verified HTTPS and completed its signed outbound call. It ends when the API and running containers confirmed nine ready replicas at 3/3/3, excess drained, 3/3 votes, no impaired zone, three workers and zero joining. The limit was 600 s. Across 106 samples the same seven EC2 machines remained and workers plus joining never exceeded three.

| Loss | First joint observation | Ready A/B/C during loss | Matching samples / loss samples | Recovery and drain | Writer heartbeats during isolation |
| --- | ---: | --- | ---: | ---: | ---: |
| A | 78.663 s | 0/4/5 | 22/29 | 40.931 s | 166 |
| B | 68.101 s | 4/0/5 | 24/30 | 41.661 s | 167 |
| C | 78.135 s | 4/5/0 | 22/29 | 40.991 s | 166 |

**Disk negative control.** The signed responder created one run-owned, encrypted, snapshot-free 1 GiB gp3 disk per zone. Each passed first and sole attachment, pending create, absent writer, exact whole-device identity, exclusive read through EOF, no prior writes or discards and no signatures, mounts, partitions or holders. The responder initialized each once and the workload's placement pin was removed. [AWS documents that unused EBS blocks can read as pseudorandom bytes](https://docs.aws.amazon.com/ebs/latest/userguide/data-protection.html).

In every matching loss sample the scheduler waited for the original zone. The app was degraded with zero ready replicas and no replacement running on another worker. The original process continued writing locally while disconnected. Its writer ID immediately before the cut was the only one during the cut and remained the same immediately after. Every attachment sample showed one attachment to the original worker, multi-attach off. No second writer or cross-zone attachment was observed. After recovery each workload again had one writer on its original disk, with unchanged random marker SHA-256 and the earlier writer history intact.

The [runner](assets/VRLT-009/pair-attempt/runner.json) passed in 2,415 s and reported 41 minutes at $1.99. The [independent inventory](assets/VRLT-009/pair-attempt/inventory.txt) confirmed zero remaining machines and zero test volumes. The shared December estimate was $83.64 of $100, including a separate VRLT-010 reservation. This run started at $76.47 with a $3.63 maximum and local load 0.72.

[Observations](assets/VRLT-009/pair-attempt/observations.json) · [State and attachments](assets/VRLT-009/pair-attempt/state-and-attachments.json.gz) · [All timing and writer files](assets/VRLT-009/pair-attempt/). Each compressed CSV preserves the 3,000 requests in sequence. Schedule time is sequence divided by 10 in seconds. Start and finish delays are microseconds relative to that schedule. Each row represents the only attempt, with HTTP status and serving slot. The three writer histories include actual worker cut and restoration times.

```sh
scripts/aws/check run VRLT-009 --ref 31b1e17b7fbe48037a90a73f47e8d13bbdca4001
```

## Earlier attempts with the all-zero check

**BLOCKED** — both additional owner-authorized live attempts completed on 2026-12-26. The final attempt verified the owned EBS disk identity, attachment, size and unmounted/unsigned whole-device state, then detected a nonzero byte during an exclusive whole-disk read. The fixture refused to format it and never acknowledged the external create operation. No zone was isolated. The authorized attempts are exhausted.

## Additional attempt 2 (final)

Test source `397508297366625b0c28eb7c4cd7eec8e57861e8`, release base `89324134c`, executable SHA-256 `ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e`. The bounded runner enrolled seven on-demand `m7i.2xlarge` hosts in three actual zones (A `us-east-1a`, B `us-east-1b`, C `us-east-1c`) with m1 independent. The verified local IAM identity matched the test stack account and region. No previous outage host or disk remained at dispatch. The distinct VRLT-010 network reservation was within the same monthly ledger. At dispatch, local load was 0.18 (limit 8) and the December estimate was $63.87 of the unchanged $100 cap; the outage runner reserved at most $3.63.

All nine required volume preparation tools were found on each of the three guest workers without package installation. The six cluster hosts matched the installed binary and formed three voting controllers and three ingress workers. The web app had nine ready replicas, 3/3/3 by zone, three available votes of three, three workers, zero joining, empty impaired zones and covered spread. Every ingress readiness endpoint gave HTTP 200; each unsigned regional TLS outbound request returned HTTP 400 with curl exit 0. The independent m1 HAProxy request to the app returned HTTPS 200 with certificate verification enabled.

The signed A volume create event selected m7 in A. AWS confirmed a newly created owned encrypted one-GiB gp3 EBS volume, without snapshot or multi-attach, with one attachment in the correct zone and instance. The live NCA API and the target's running-container inventory confirmed the matching create operation was still pending, external identity absent, correct target and zone, and no workload writer. The remote guard passed exact NVMe aliases and serial, disk size and generation, no mounts, partitions or holders, no known signatures, initial exclusive read-only whole-block descriptor checks and zero recorded writes/discards. The Python scanner then stopped with `zero_read_nonzero_byte`. That label is emitted only after `os.read` has returned a full 1 MiB block that differs from all-zero bytes. The scanner could not establish complete blankness, so the existing safety gate prevented `mkfs.ext4` and the external create callback. No disk contents or identifiers were emitted. AWS documents that unused or reused EBS raw blocks are logically empty and may contain cryptographically pseudorandom bytes. This establishes that requiring every raw byte of a newly created volume to be zero was an invalid fixture assumption. The observed data is consistent with that documented behavior; the guard revealed no contents and gives no evidence of residual customer data. The live failure was in preparing the fixture's disk, before any of the outage assertions could be evaluated. [Amazon EBS data security](https://docs.aws.amazon.com/ebs/latest/userguide/data-protection.html).

The replacement scanner had also been checked offline on two individually owned read-only loop block devices of one GiB: it read the blank device exactly to EOF and detected a nonzero final byte on the other. The actual guest report therefore identifies the read content guard rather than conflating data, missing command or I/O errors.

At the readiness deadline the workload remained with zero ready replicas, volume state `creating`, and no committed matching external identity. The zonal disk remained attached only to m7. The web app and three votes were still healthy. The fixture created and deleted one EBS volume. The bounded runner returned 1 after 363 seconds, reporting 7 minutes and $0.34. Independent cleanup confirmed zero nonterminated VRLT-009 hosts and zero owned-tag VRLT-009 volumes. Final runner ledger reported `0 machines; December is at $64.21 of $100, day 26 of 31`; any remaining machines counted there belong to concurrent work, as the independent record-filtered inventory shows.

| Isolation | Before cut | GETs sampled / required | Deployment, outage voting/spread, outbound and recovery | Disk negative control |
| --- | --- | --- | --- | --- |
| A | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| B | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| C | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |

Raw evidence: [observations](assets/VRLT-009/additional-attempt-2-observations.json), [console](assets/VRLT-009/additional-attempt-2-console.txt), [binary hash](assets/VRLT-009/additional-attempt-2-binary.sha256), [runner result](assets/VRLT-009/additional-attempt-2-runner.json), [independent inventory](assets/VRLT-009/additional-attempt-2-inventory.txt).

The pinned command for this attempt was:

```sh
scripts/aws/check run VRLT-009 --ref 397508297366625b0c28eb7c4cd7eec8e57861e8
```

A future separately authorized verification would need to distinguish AWS-attested logical emptiness from the fixture's byte-level zero requirement while preserving the strict owner, fresh-create, identity, attachment, mount, partition, signature and writer safeguards. No additional attempt is scheduled under the present authorization.

## Additional attempt 1

Test source `043f41711357b706b2423961d587e83d913cff87`, release base `89324134c`, executable SHA-256 `ad8297084710b8c05a0dd0a0aebf4d918a6e42cfecaacda0969cfa3c7976661e`. The approved bounded runner used seven on-demand `m7i.2xlarge` machines across the same three actual AWS zones and the same independent m1 HAProxy topology. Before dispatch STS confirmed the verified local IAM user and the test stack account and region. Local load was 0.95, below 8. The runner reserved at most $3.63 within the unchanged $100 monthly cap.

The six enrolled cluster machines matched the executed binary hash and actual zones. Three voters and three ingress workers joined. There were 3/3 voters, three workers, zero joining, empty impaired zones, covered spread, and nine ready web replicas at 3/3/3 across the zones. All ingress `/ready` checks returned 200, all three regional TLS outbound requests returned 400 with curl exit 0, and a request through m1 returned HTTPS 200 with certificate verification enabled.

The signed A create event attached the new encrypted one-GiB gp3 EBS volume to m7 in A. All six metadata guards passed, followed by the exact whole-device NVMe by-id, serial, size, read-write, layout, unmounted and signature guards. The complete comparison to `/dev/zero` failed at `full_device_zero_read`. The guard recorded exit 1 from its shell wrapper, which did not preserve the underlying comparator exit. No formatting command or external create completion could run after this failure. At the single readiness deadline the disk workload had zero ready replicas, volume state `creating`, and no committed matching external identity. EC2 still reported exactly one attachment to m7 in A. The web app had its original 3/3/3 ready replicas and the cluster's 3/3 votes. No loss, capacity load, during-loss deployment, recovery or writer control started.

For diagnosis, GNU diffutils 3.12 on the Linux laptop compared a new one-GiB sparse blank file and its own read-only loop device successfully to `/dev/zero` (`cmp` exit 0); a nonzero byte at the last byte yielded exit 1. This was an offline fixture diagnostic, with no AWS resource or product code touched. The live guard did not distinguish an absent guest command, I/O failure and genuine nonzero data. The next check will preserve whole-device blankness and independently verify the read, length, kernel disk identity, write counters and guest device tools. Product source also requires the volume to be available/resizing with a committed external ID before mounting the disk. In this run the create callback did not occur.

The bounded runner returned 1 after 362 seconds, seven billed minutes costing $0.33. The check confirmed one test volume created and deleted, and the independent final inventory found zero nonterminated VRLT-009 machines and zero VRLT-009-owned-tag volumes. The runner showed zero machines total and December estimate $58.39 of $100.

| Isolation | Before cut | GETs sampled / required | Deployment, outage voting/spread, outbound and recovery | Disk negative control |
| --- | --- | --- | --- | --- |
| A | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| B | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| C | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |

Raw evidence: [observations](assets/VRLT-009/additional-attempt-1-observations.json), [console](assets/VRLT-009/additional-attempt-1-console.txt), [binary hash](assets/VRLT-009/additional-attempt-1-binary.sha256), [runner result](assets/VRLT-009/additional-attempt-1-runner.json), [independent inventory](assets/VRLT-009/additional-attempt-1-inventory.txt).

Reproduce the fixture from its pinned source with the approved runner:

```sh
scripts/aws/check run VRLT-009 --ref 043f41711357b706b2423961d587e83d913cff87
```

## Previous verification round

Both previous live rechecks completed on 2026-12-26. Neither reached a zone isolation because the real, externally provisioned gp3 disk could not be made ready in the fixture. The second run observed a healthy zonal cluster with the corrected vote reporting and all nine stateless replicas ready.

### Final attempt

Test source `49348558089b34a60fcec2d84d7fff0ff1757a4f` includes the zone-status fix `41128a6835fa5f455f227fa0f5c327e9225a5046` (cherry-picked as the test commit). Executed binary SHA-256 `b32a547960c9eec003e6489895ee3ea8e5a1be506e49270a28ffe6c0d11d1910`. Its separate build-time digest points to the dormant fixture provisioner; no product behavior was patched for the fixture. Both [ordinary candidate build](https://github.com/nabedra/container-apps/actions/runs/51966345541) and [fixture-digest build](https://github.com/nabedra/container-apps/actions/runs/51966345678) succeeded.

The approved AWS runner started seven on-demand `m7i.2xlarge` hosts in us-east-1 in its inside-only security group. The independent m1 HAProxy and load client was outside the NCA cluster and was never selected as a fault target. The six cluster hosts matched the built executable hash and actual AWS zones. The actual voting and ingress roles were:

| Zone | AWS AZ | AZ ID | Voter | Ingress worker |
| --- | --- | --- | --- | --- |
| A | us-east-1a | use1-az1 | m4 | m7 |
| B | us-east-1b | use1-az2 | m2 | m5 |
| C | us-east-1c | use1-az4 | m3 | m6 |

Before the initial app deployment, after all nine replicas were ready and again at the failed disk readiness deadline, the actual zone policy returned 3/3 votes, empty impaired zones, 3 workers, 0 joining and `covered` spread. The app returned exactly 3 ready replicas in every zone. All three ingress machines returned HTTP 200 on their private `/ready` endpoint and TLS-authenticated HTTP 400 for unsigned regional AWS SSM outbound calls (curl exit 0). The independent m1 request to the app through HAProxy and real NCA ingress returned HTTPS 200 with certificate verification enabled. This establishes initial healthy zonal coverage, but neither an outage nor the 300-second load threshold.

The signed external volume responder received the genuine A `volume.create` event and attached its owned encrypted 1 GiB gp3 disk to m7 (A). An independent EC2 read confirmed it had no snapshot or multi-attach, state `in-use` and exactly one attached instance belonging to the test. The provider then logged `RuntimeError` before the observation that the exact blank device had been initialized. The response was guarded in the fixture by checks of the AWS volume and attachment metadata, exact NVMe by-id and serial, whole-device size, mount/partition/signature absence and zero contents. The run did not capture which check or command returned the error. After one readiness wait, the A disk workload still had zero ready replicas while the web workload retained 3/3/3 ready. No disk initialization or writer was verified, and no outage could validly start.

The final runner completed with code 1 after 364 seconds, seven billed minutes costing $0.33. The check confirmed one gp3 created and deleted, with its absence verified after deletion. An independent post-run EC2 read also found zero volumes and zero nonterminated machines for this exact owned run.

| Isolation | Before cut | GETs sampled / required | Deployment, outage voting/spread, outbound and recovery | Disk negative control |
| --- | --- | --- | --- | --- |
| A | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| B | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |
| C | Initial 3/3/3 ready, six-replica load untested | 0 / 3,000 | unobserved | unobserved |

Final raw evidence: [observations](assets/VRLT-009/attempt-2-observations.json), [console](assets/VRLT-009/attempt-2-console.txt), [binary hash](assets/VRLT-009/attempt-2-binary.sha256), [runner result](assets/VRLT-009/attempt-2-runner.json), [independent owned-run inventory](assets/VRLT-009/attempt-2-inventory.txt).

### First live attempt

Test source `77f273126ea171d18649f695d4900681079adacd`, product base `8687248290efd9562281f9c2ddbf3dfcd9d5f39d`, executable SHA-256 `c72f5f9fd7bba811c3d9488488548ae0b0e94f331bad959dec19c35dd054b6e1`. An identical seven-host topology enrolled three voters and three ingress workers with matching hashes and zones. The zone policy was deployed with the three real subnets and the private registry returned the exact dormant helper digest. The signed external volume responder received `volume.create` for A, made one genuine encrypted gp3 disk and attached it to m7 (A).

The fixture's create completion returned `ForbiddenError`. The product requires a live infrastructure-job credential for `initialize_ebs` (the guard in `daemon/src/state/volumes.rs`, lines 722–736). The external webhook responder used an admin credential, which is not that job credential. The first attempt waited once, timed out before it could launch a loss, and deleted the single test volume after it became available. The runner finished in 320 seconds, six billed minutes costing $0.31; it handled termination of all seven test instances.

First raw evidence: [observations](assets/VRLT-009/attempt-1-observations.json), [console](assets/VRLT-009/attempt-1-console.txt), [binary hash](assets/VRLT-009/attempt-1-binary.sha256), [runner result](assets/VRLT-009/attempt-1-runner.json). Public [candidate build](https://github.com/nabedra/container-apps/actions/runs/51963533227). The earlier offline [preflight](assets/VRLT-009/preflight.txt) documented the runner limitation before opt-in three-zone placement was added.

The next live check would require an independently verified working real disk provider fixture with precise per-guard diagnostics before executing every frozen observation across all three zones. At that point both permitted attempts were complete.

Reproduce the respective fixture from its pinned source with the approved runner:

```sh
scripts/aws/check run VRLT-009 --ref 77f273126ea171d18649f695d4900681079adacd
scripts/aws/check run VRLT-009 --ref 49348558089b34a60fcec2d84d7fff0ff1757a4f
```
