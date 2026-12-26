# VRLT-009 live collection

Run the read-only preflight from the repository root:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-009/preflight.py
```

The live launcher uses the approved AWS check runner with seven disposable machines, placed across
three actual availability zones. It runs from the independent m1 control and load client. NCA enrolls
one voting controller and one ingress worker in each zone. The private health-checked TCP load balancer
on m1 passes TLS through to the real NCA ingress without terminating or bypassing certificate verification.
The dedicated fault rules cut input, output and forwarded network traffic on both cluster hosts in each
selected zone. A separate local timer removes those rules even if the fault process dies. No shared AWS
network resource is changed. The test records the actual AZ IDs and keeps the same fixed fleet throughout.

Run the check from an isolated Linux checkout of the pushed check source:

```sh
scripts/aws/check run VRLT-009 --ref <pushed-test-commit>
```

Each pre-loss capacity exercise creates three fresh two-replica copies of the same pinned stateless
app. Each copy has a distinct ID and DNS name on the signed test certificate. A machine label limits
each copy to the two surviving zones, one ready slot per zone. The fixture checks the API, Docker
allocations and each HTTPS route, then sends 3,000 scheduled GETs over 300 seconds, round-robin across
the three routes. Responses must identify a slot of the requested app, and all six must serve traffic.
The primary app keeps its original nine replicas. The fixture removes all six copies and confirms
3/3/3 spread and three votes before the cut. Only the primary route receives the 3,000 outage GETs.
Worker outbound checks use a TLS-verified signed regional STS call from the worker's own instance role.

The external responder accepts signed, request-scoped volume events for the three test workloads.
Only a fresh encrypted one-GiB gp3 disk created by this run without a snapshot or multi-attach can
be initialized. The responder verifies the original unattached state, exact run and fixture tags,
first sole attachment to the requested worker, pending create, absent committed external identity
and absent writer. It verifies the whole-device NVMe by-id path, serial, kernel disk sequence and
size, with no mounts, partitions, holders, known signatures, writes or discards. It still reads the
entire device exclusively, rejecting a read error or any size discrepancy. [Amazon EBS data
security](https://docs.aws.amazon.com/ebs/latest/userguide/data-protection.html) explicitly permits
pseudorandom unused blocks. Only the requirement that every byte read as zero was removed.
The responder creates ext4 once and reports the external ID and device path. A reattachment requires
the existing filesystem and label. It cannot authorize formatting. The workload writes a random
marker and a distinct heartbeat per process. The fixture verifies the mounted disk's serial, marker
hash and append-only writer history across isolation. The built-in machine provisioner has a dormant
fixture image and must never run.

For each loss, coordinate the client clock and the effective outage start, then run this sampler once:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-009/traffic.py A "$HTTPS_URL" "$START_UTC" A-requests.jsonl --web
```

Repeat for B and C after restoring health and spread. `START_UTC` is the future Unix timestamp of
the coordinated outage start. The isolation controller must independently record when the cut became
effective and when it was restored; a request sample is valid for this record only if its scheduled
300-second window is covered by the observed outage. Each output contains 3,000 scheduled GETs,
both attempt timings where a request retries, and the per-zone summary. Normal TLS verification is
enabled. The time limit includes retry and any scheduler delay. Keep first failures separate from
final failures. The exit code tests only the HTTPS threshold and is insufficient for a record verdict.
Compress the raw JSONL before archiving it if necessary.

Collect the following as separate timestamped raw observations for **each** zone. The three columns
remain independently unverified until real observations exist.

| Observation | A | B | C |
| --- | --- | --- | --- |
| Before loss, nine ready stateless replicas with verified 3/3/3 zone distribution | pending | pending | pending |
| Demonstrate six replicas can handle the 10 GET/s offered load | pending | pending | pending |
| Verified network isolation for the full 300 s of the traffic sample | pending | pending | pending |
| At least 2,997/3,000 GETs succeed within 5 s including any single retry | pending | pending | pending |
| Deploy command start and successful completion within 120 s during loss | pending | pending | pending |
| Successful outbound calls from both survivor zones during loss, with observed source AZ | pending | pending | pending |
| Impaired zone excluded, voting members reachable 2/3, spread degraded | pending | pending | pending |
| Restore actual ingress and egress, timestamp the point both are healthy | pending | pending | pending |
| Automatic return to 3/3/3 ready replicas within 600 s of restoration; drain excess and observe worker count against configured limit throughout | pending | pending | pending |
| During loss the volume workload in the lost zone waits; record volume AZ, attachment audit and writer history showing no cross-zone attachment or second writer | pending | pending | pending |
| After recovery read original volume identity and contents, compare to pre-loss contents | pending | pending | pending |

Use the instance and volume IDs, application state snapshots, AWS attachment history and workload
writer logs to support the disk negative control. A single terminal snapshot cannot establish the
absence of transient attachments or concurrent writers. Preserve raw evidence for worker count,
spread and votes across the loss and recovery intervals. All three zones must meet every criterion.
