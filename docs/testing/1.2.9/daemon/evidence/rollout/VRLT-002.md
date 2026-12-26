# VRLT-002 — Private API writes survive one voter loss

**PARTIAL_PASS.** All nine observations passed in the Docker quorum drill. The three verified AWS zones, actual stable AWS endpoint, and ingress-worker app placement remain unobserved.

## Second round, attempt 1 (2026-12-26)

Eight real `m7i.xlarge` EC2 machines were launched across three zones by the bounded runner. The three controller slots and three ingress worker slots occupied `us-east-1a`, `us-east-1b`, and `us-east-1c` (`use1-az1`, `use1-az2`, and `use1-az4` respectively). All eight IMDS instance identities were distinct and their private addresses matched the runner. All seven NCA participant binaries matched. The private fixture registry served the exact digest embedded in the binary's build-only Cargo configuration; the capacity-only job has fixed bounds of three workers and the normal machine profile cannot launch EC2 workers.

The check enrolled the controllers and workers and submitted the zone policy. Its next predicate required a `covered` spread and zero impaired zones. The predicate stayed false for 180 seconds without recording the returned state. This ended the check before it observed NCA's reported AWS identity, worker count, app placement, or the private endpoint writes and voter transition scenarios. The cause was not established. The next check should capture the actual zone and ingress status before judging placement and then exercise the independent quorum scenarios.

- Check commit `00785c0051285567eb4470f5fc5cbc4d4c892810`, [build 51962845431](https://github.com/nabedra/container-apps/actions/runs/51962845431), [binary hash](assets/VRLT-002/round2-attempt1-binary.sha256) and [plain build hash](assets/VRLT-002/round2-attempt1-plain.sha256).
- AWS runner `1226-145520-1699` ended after approximately five minutes at $0.07. [Runner result](assets/VRLT-002/round2-attempt1-done.json), [observations](assets/VRLT-002/round2-attempt1-observations.json), [console](assets/VRLT-002/round2-attempt1-console.txt).

```sh
scripts/aws/check run VRLT-002 --ref 00785c0051285567eb4470f5fc5cbc4d4c892810
```

## Run

- Product commit `c4f73158385ee12067bfe86e0937749c72eb4a55`; check commit `9d18c7b01620998dc9e38095e8ca9b04e153f6f2`.
- Binary SHA-256 `f1f48ab06ec97b6d1875b0c966ada6ae8ceac64b0c750485e4279fe7ef0523eb`.
- [GitHub runner 51958331758](https://github.com/nabedra/container-apps/actions/runs/51958331758) succeeded. Four Docker machine containers on one Linux runner and bridge network; the fourth joins as a replacement controller. A loopback TCP relay with manually selected reachable controller passes encrypted TLS and API requests unchanged. Docker pause isolates voters. No AWS resources were created.
- [Observed values](assets/VRLT-002/observations.json) and [binary hash](assets/VRLT-002/binary.sha256).

## Observations against the frozen criteria

| Criterion | Observed |
| --- | --- |
| Three verified AWS zones with ingress workers, three votes, controllers reserved for cluster work and outside worker count | Three local voters reported available quorum. Controller drain-status API returned HTTP 200 and `worker_count=0`. Real verified zones, ingress workers and app placement were not tested. |
| Stable private endpoint writes before and during leader isolation | Initial machine-label write returned HTTP 200 and the label was present. Pausing the leader left two voters that elected a different leader. A second write through the same relay endpoint returned HTTP 200 and the label was present. AWS endpoint behavior was not tested. |
| Restore leader and verify its state | The unpaused original leader showed both committed labels. |
| Replace voter with majority, catch up before retirement, verify writes | Three voters and available quorum before the join. Replacement read both historical labels before retiring the old voter. A write during the join transition returned HTTP 200 and appeared on the replacement. After retirement, quorum was available with three voters including the replacement, the next write returned HTTP 200 and state was present on all three remaining controllers. |
| Negative control: sole remaining vote cannot commit | Two voters paused, quorum unavailable, write returned HTTP 503. The rejected label remained absent on all three voters after restoration. |

## Missing evidence and next check

Repeat on three controllers in three distinct verified AWS availability zones with ingress workers. Deploy an app and show its pods avoid controllers while the worker count excludes them. Exercise the real stable private AWS endpoint, including its target health and failover under voter isolation and replacement. The AWS check runner currently places its primary test machines in one subnet and lacks load-balancer and CloudFormation permissions needed for this fixture. The remaining live check needs an authorized multi-zone fixture with those capabilities.

## Repeat the Docker drill

```sh
gh workflow run record.yml -f record=VRLT-002 -f ref=9d18c7b01620998dc9e38095e8ca9b04e153f6f2 -f 'command=bash docs/testing/1.2.9/daemon/helpers/VRLT-002/run.sh daemon/target/release/nca "$RECORD_OUT"'
```
