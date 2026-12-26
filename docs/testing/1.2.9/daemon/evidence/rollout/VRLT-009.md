# VRLT-009 — Each single zone can fail and return

**BLOCKED** — first live recheck, 2026-12-26. Test source `77f273126ea171d18649f695d4900681079adacd`, product base `8687248290efd9562281f9c2ddbf3dfcd9d5f39d`, built executable SHA-256 `c72f5f9fd7bba811c3d9488488548ae0b0e94f331bad959dec19c35dd054b6e1`. The executable includes only the build-time digest of the dormant fixture provisioner; no product behavior was patched.

The approved AWS runner started seven on-demand `m7i.2xlarge` hosts in us-east-1, all within its inside-only security group. The independent m1 control and load client was outside the NCA cluster and was never selected as a fault target. The test identified these real EC2 availability zones and roles.

| Zone | AWS AZ | AZ ID | Voter | Ingress worker |
| --- | --- | --- | --- | --- |
| A | us-east-1a | use1-az1 | m4 | m7 |
| B | us-east-1b | use1-az2 | m2 | m5 |
| C | us-east-1c | use1-az4 | m3 | m6 |

All six enrolled cluster hosts had the expected binary hash and actual AWS zone. The three voters and three ingress workers joined, the zone policy was deployed with the three real subnets and the private registry returned the exact dormant helper digest. The signed external volume responder received a `volume.create` for A, made one genuine encrypted gp3 disk and attached it to m7 (A).

The fixture's create completion then returned `ForbiddenError`. The product requires a live infrastructure-job credential for `initialize_ebs` (the guard in `daemon/src/state/volumes.rs`, lines 722–736). The external webhook responder used an admin credential, which is not that job credential. This is a fixture problem. The test waited once, timed out before it could launch a loss, and cleaned up the single test volume after it became available. The runner finished in 320 seconds, with six billed minutes costing $0.31; it handled termination of its own seven test instances.

| Isolation | HTTPS GETs sampled / required | Deploy, outbound, quorum, spread and recovery | Disk negative control |
| --- | --- | --- | --- |
| A | 0 / 3,000 | unobserved | unobserved |
| B | 0 / 3,000 | unobserved | unobserved |
| C | 0 / 3,000 | unobserved | unobserved |

No zone outage occurred. The next attempt must initialize its verified, brand-new owned gp3 disk before using the supported external completion contract. It must then observe all three frozen drills, including HTTPS load and the negative control. The previous offline [preflight](assets/VRLT-009/preflight.txt) documented the runner limitation before opt-in three-zone placement was added.

Evidence: [observations](assets/VRLT-009/attempt-1-observations.json), [console](assets/VRLT-009/attempt-1-console.txt), [binary hash](assets/VRLT-009/attempt-1-binary.sha256), [runner result](assets/VRLT-009/attempt-1-runner.json). Public [candidate build](https://github.com/nabedra/container-apps/actions/runs/51963533227).

Reproduce the first-attempt fixture from its pinned source with the approved runner:

```sh
scripts/aws/check run VRLT-009 --ref 77f273126ea171d18649f695d4900681079adacd
```
