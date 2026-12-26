# VRLT-009 live collection

Run the read-only preflight from the repository root:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-009/preflight.py
```

The live check requires an approved runner that can provision a disposable three-zone cluster,
isolate all network paths of one zone, restore them, and clean up its NAT and load balancer resources.
Run from a client outside the three failure domains. Record the actual AZ IDs for A, B and C from AWS
and use the same cluster throughout. Preserve the runner's product binary SHA-256, machine types,
timestamps and cloud inventory. No live launcher is supplied with this preflight.

For each loss, coordinate the client clock and the effective outage start, then run this sampler once:

```sh
python3 docs/testing/1.2.9/daemon/helpers/VRLT-009/traffic.py A "$HTTPS_URL" "$START_UTC" A-requests.jsonl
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
