# VRLT-002 — Private API writes survive one voter loss

**PASS (frozen criteria).** The final live AWS drill observed each required role, placement, private API write, quorum transition and negative control. The runner exited 1 because its additional MachineScale status consistency assertion found a product defect: the three controllers independently reported the same three actual votes with quorum, but MachineScale wrongly reported zero. The defect is tracked by [#895](https://github.com/nabedra/container-apps/issues/895). Both readings and the nonzero runner result are retained below.

## Second round, attempt 2 (2026-12-26)

- Check commit `56f9de226ca4acebddb4b0bd97036fef4d15381a`. Patched release-configuration build from [GitHub runner 51962845431](https://github.com/nabedra/container-apps/actions/runs/51962845431), binary SHA-256 `c72f5f9fd7bba811c3d9488488548ae0b0e94f331bad959dec19c35dd054b6e1`. All seven installed participant binaries matched. [Binary hash](assets/VRLT-002/round2-attempt2-binary.sha256), [plain build hash](assets/VRLT-002/round2-attempt2-plain.sha256).
- AWS runner `1226-150535-847`, eight real `m7i.xlarge` spot machines (four CPUs and 15 GB RAM reported by the host). Approximately five minutes and $0.08; zero fixture EC2 machines remained after runner cleanup. [Runner result](assets/VRLT-002/round2-attempt2-done.json), [observations](assets/VRLT-002/round2-attempt2-observations.json), [zone-status snapshots](assets/VRLT-002/round2-attempt2-zone-status.json), [console](assets/VRLT-002/round2-attempt2-console.txt).
- m1 hosted the test's TLS-passthrough endpoint on its private VPC address. The runner's private security group permits inbound connections only from its members. The relay selects a reachable TCP listener on each connection. API authentication, the shared cluster-issued certificate name and encrypted traffic pass through to the real controller. Voter isolation stops only the selected machine's NCA systemd service.
- The normal test build omits the release-time AWS helper image digest. The sole build modification set that digest through a Cargo environment configuration patch. It points to the existing deterministic VAWS-004 fixture image in the privately bound test registry, with its manifest digest verified live. The fleet was fixed at three already enrolled ingress workers and the capacity-only responder had zero runs. No launch or helper behavior was substituted into the quorum or placement checks.

| Frozen criterion | Actual live observation |
| --- | --- |
| Three controllers in three distinct verified AWS zones with ingress workers; show three votes | Eight distinct real EC2 instance identities were checked via IMDS and private runner addresses. NCA reported m2 in `us-east-1b` (`use1-az2`), m3 in `us-east-1c` (`use1-az4`), and m4 in `us-east-1a` (`use1-az1`), all active controllers and matching their instance identity and zone. Each controller independently returned the identical three voter IDs and available quorum. Workers m5, m6 and m7 had the same respective AWS zones, with active ingress roles, private `/ready` HTTP 200 on all three, and unsigned regional SSM HTTPS HTTP 400 on all three, demonstrating actual outbound TLS connectivity. AWS subnet policy verification succeeded and no zone remained impaired. |
| No app pods on the controllers and no controller in the worker count | Cluster status counted six enrolled machines. MachineScale reported min=max=3, three workers, zero joining. The controller drain status returned HTTP 200 and `worker_count=3`. Three genuine Ready BusyBox app pods ran on m7 (A), m5 (B), and m6 (C), one per zone. The three controllers each still had 3.65 allocatable CPU cores and approximately 14.97 GB allocatable memory, enough for the 0.1-CPU/32-MiB pod, so placement exclusion was observed with available controller resources. The bootstrap controller m2 retained the ingress flag set by `nca setup` and still held no app pods. |
| Stable private endpoint write, isolate leader, commit second with two voters | The first label write through the private HTTPS address returned HTTP 200 via m2 and was committed. Stopping leader m2 removed its listener. m3 and m4 remained reachable, elected a different leader and held quorum. The next write through the identical private endpoint automatically used m3, returned HTTP 200 and was present on both surviving controllers. |
| Restore leader and verify its state | Restarted m2 and read both historical committed labels through its local controller API. |
| Replace voter: verify majority before joining, catch up replacement before retiring old voter, verify state and a write through each transition | All three original voters were present with quorum before joining m8, and a write returned HTTP 200 and was visible. Joining m8 produced two local quorum samples with three voters and zero unavailability. m8 joined in m2's zone as a learner and had all historical labels while old m2 still voted. A new endpoint write returned HTTP 200 and appeared on m8 before retirement. Retiring m2 with `nca machine leave` gave five quorum samples with voter counts of three and four and zero unavailability. After retirement, quorum held with precisely three voters including m8 and excluding m2. The endpoint was identical, its next write returned HTTP 200, and all historical and transition labels were present on all three remaining controllers. |
| Negative control: isolate two voters and demonstrate sole remaining vote cannot commit | Stopped m4 and m8, leaving only m3's API listener reachable. m3 reported quorum unavailable. The same private endpoint returned HTTP 503 for the control write. After restoring quorum, all three remaining voters lacked the rejected label. |

### Additional status defect (outside the frozen behavioral checks)

The runner marked one combined inventory assertion failed before continuing through all remaining checks. It additionally required MachineScale `votes={available:3,total:3}`. All three live controller APIs instead independently returned `votes={available:0,total:0}` from MachineScale while their local cluster status showed the same three voter IDs and available quorum. All workers were correctly counted and all ingress zones healthy. Global `spread` remained `degraded` even with the actual application's own reported `spread=covered` and ready counts of 1 in every zone. The capacity field was `unverified` as designed; no physical peak-capacity proof is claimed here.

The source explains the inconsistent response. `daemon/src/state/shortage.rs` reads the `raft_meta` key `voters` and defaults to an empty vector, while Raft persists the membership under `sm_membership` in `daemon/src/raft/log.rs` and `daemon/src/raft/sm.rs`. `daemon/src/state/zones.rs` computes MachineScale votes and global spread from that empty result. The failed assertion in the raw log is preserved. The rubric's direct three-voter and quorum observations all passed, and no further VRLT-002 run is authorized.

```sh
scripts/aws/check run VRLT-002 --ref 56f9de226ca4acebddb4b0bd97036fef4d15381a
```

## Second round, attempt 1 (2026-12-26)

Eight real `m7i.xlarge` EC2 machines were launched across three zones by the bounded runner. The three controller slots and three ingress worker slots occupied `us-east-1a`, `us-east-1b`, and `us-east-1c` (`use1-az1`, `use1-az2`, and `use1-az4` respectively). All eight IMDS instance identities were distinct and their private addresses matched the runner. All seven NCA participant binaries matched. The private fixture registry served the exact digest embedded in the binary's build-only Cargo configuration; the capacity-only job has fixed bounds of three workers and the normal machine profile cannot launch EC2 workers.

The check enrolled the controllers and workers and submitted the zone policy. Its next predicate required a `covered` spread and zero impaired zones. The predicate stayed false for 180 seconds without recording the returned state. This ended the check before it observed NCA's reported AWS identity, worker count, app placement, or the private endpoint writes and voter transition scenarios. The cause was unresolved at that time. The second attempt captured the zero-vote MachineScale status defect and exercised the remaining scenarios.

- Check commit `00785c0051285567eb4470f5fc5cbc4d4c892810`, [build 51962845431](https://github.com/nabedra/container-apps/actions/runs/51962845431), [binary hash](assets/VRLT-002/round2-attempt1-binary.sha256) and [plain build hash](assets/VRLT-002/round2-attempt1-plain.sha256).
- AWS runner `1226-145520-1699` ended after approximately five minutes at $0.07. [Runner result](assets/VRLT-002/round2-attempt1-done.json), [observations](assets/VRLT-002/round2-attempt1-observations.json), [console](assets/VRLT-002/round2-attempt1-console.txt).

```sh
scripts/aws/check run VRLT-002 --ref 00785c0051285567eb4470f5fc5cbc4d4c892810
```

## Original Docker drill (PARTIAL_PASS at that time)

All nine observations passed in the Docker quorum drill. That run lacked the real AWS zones, stable private AWS endpoint, and ingress-worker app placement now observed above.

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

## Missing evidence identified by the original Docker drill

Repeat on three controllers in three distinct verified AWS availability zones with ingress workers. Deploy an app and show its pods avoid controllers while the worker count excludes them. Exercise the real stable private AWS endpoint, including its target health and failover under voter isolation and replacement. The AWS check runner currently places its primary test machines in one subnet and lacks load-balancer and CloudFormation permissions needed for this fixture. The remaining live check needs an authorized multi-zone fixture with those capabilities.

## Repeat the Docker drill

```sh
gh workflow run record.yml -f record=VRLT-002 -f ref=9d18c7b01620998dc9e38095e8ca9b04e153f6f2 -f 'command=bash docs/testing/1.2.9/daemon/helpers/VRLT-002/run.sh daemon/target/release/nca "$RECORD_OUT"'
```
