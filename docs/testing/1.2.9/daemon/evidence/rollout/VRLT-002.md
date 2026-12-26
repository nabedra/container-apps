# VRLT-002 — Private API writes survive one voter loss

**PARTIAL_PASS.** All nine observations passed in the Docker quorum drill. The three verified AWS zones, actual stable AWS endpoint, and ingress-worker app placement remain unobserved.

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
