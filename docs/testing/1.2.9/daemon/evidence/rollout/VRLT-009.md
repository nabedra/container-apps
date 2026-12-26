# VRLT-009 — Each single zone can fail and return

**BLOCKED** — both live rechecks completed, 2026-12-26. The two permitted attempts have been used. Neither reached a zone isolation because the real, externally provisioned gp3 disk could not be made ready in the fixture. The second run did observe a healthy zonal cluster with the corrected vote reporting and all nine stateless replicas ready. No outage or restoration verdict can be inferred from that observation.

## Final attempt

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

## First live attempt

Test source `77f273126ea171d18649f695d4900681079adacd`, product base `8687248290efd9562281f9c2ddbf3dfcd9d5f39d`, executable SHA-256 `c72f5f9fd7bba811c3d9488488548ae0b0e94f331bad959dec19c35dd054b6e1`. An identical seven-host topology enrolled three voters and three ingress workers with matching hashes and zones. The zone policy was deployed with the three real subnets and the private registry returned the exact dormant helper digest. The signed external volume responder received `volume.create` for A, made one genuine encrypted gp3 disk and attached it to m7 (A).

The fixture's create completion returned `ForbiddenError`. The product requires a live infrastructure-job credential for `initialize_ebs` (the guard in `daemon/src/state/volumes.rs`, lines 722–736). The external webhook responder used an admin credential, which is not that job credential. The first attempt waited once, timed out before it could launch a loss, and deleted the single test volume after it became available. The runner finished in 320 seconds, six billed minutes costing $0.31; it handled termination of all seven test instances.

First raw evidence: [observations](assets/VRLT-009/attempt-1-observations.json), [console](assets/VRLT-009/attempt-1-console.txt), [binary hash](assets/VRLT-009/attempt-1-binary.sha256), [runner result](assets/VRLT-009/attempt-1-runner.json). Public [candidate build](https://github.com/nabedra/container-apps/actions/runs/51963533227). The earlier offline [preflight](assets/VRLT-009/preflight.txt) documented the runner limitation before opt-in three-zone placement was added.

The next live check would require an independently verified working real disk provider fixture with precise per-guard diagnostics before executing every frozen observation across all three zones. Both permitted attempts are complete, so no additional run is scheduled.

Reproduce the respective fixture from its pinned source with the approved runner:

```sh
scripts/aws/check run VRLT-009 --ref 77f273126ea171d18649f695d4900681079adacd
scripts/aws/check run VRLT-009 --ref 49348558089b34a60fcec2d84d7fff0ff1757a4f
```
