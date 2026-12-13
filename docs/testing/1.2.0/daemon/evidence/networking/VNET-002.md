# VNET-002 service and slot DNS

## Six-machine fixture with continuous worker sampling

Candidate `1210b1c15509dac6131bdd539efc1d62a90c70de27e08e3ef441faa70f91d2dd` ran on controllers m1, m2 and m4 and workers m3, m5 and m6. The initial release placed one replica on each worker. All three surges preserved slots 0 through 2 and their `NCA_SLOT` values. Two intermediate releases placed two replicas on one worker. The third surge settled with one replica on each worker again.

Each worker ran a sampler in its own host network namespace using the cached fixture Python image. A separate NCA observer app retained the worker's connection grant throughout the campaign. The sampler sent one service query and four slot queries, including the never-allocated slot 3, directly to the worker's `nca0` UDP listener every 100 ms. All three samplers recorded the full initial service and slot set before the first surge.

All three workers recorded slot 2 withdrawn during the probe failure, restored at its original address, withdrawn at scale two, and restored at `100.64.2.22` at scale three. The cluster marked m3 unreachable 64.265 seconds after the daemon stopped. Its sampler recorded 682 complete rounds with no replies during the 68.265-second outage. The two unaffected workers recorded 10 and 20 complete rounds with slot 2 withdrawn. Slot 2 moved from m3 to m5 at `100.64.4.21` and retained `NCA_SLOT=2`. After restart, m3 captured 10 empty boot rounds and five complete rounds with the reassigned slot 2 before app stop. Its trace continued through the receipt for the stopped view.

| Worker | Rounds | Answers compared | Answers with one eligible expected set | Timeouts | Empty rounds after the stopped view was applied | Maximum gap |
|---|---:|---:|---:|---:|---:|---:|
| m3 | 2,262 | 7,805 | 6,282 | 3,420 | 39 | 102.045 ms |
| m5 | 2,263 | 11,315 | 8,387 | 0 | 40 | 100.901 ms |
| m6 | 2,264 | 11,320 | 8,395 | 0 | 43 | 107.059 ms |

All 30,440 comparable answers agreed with the 2,438 captured controller snapshots, using each worker's reported view as a lower bound. The replay checked the authoritative flags and cardinality of another 85 m3 answers while waiting for the first receipt after the active marker. The restart segment contains the empty boot rounds, the full replacement set, and the beginning of the stop withdrawal. The replay rejected the injected second owner for slot 0. All six daemons returned to active state and the cluster retained quorum with three voters.

```bash
set -o pipefail
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon
candidate=/home/dev/.cache/nca120-cargo/release/nca
# Use the enrolled six-machine fixture and the cached fixture images.
bash "$base/helpers/lifecycle/VLIFE-003/install-bin.sh" "$candidate" m1 m2 m4 m3 m5 m6
output=$(mktemp -d)
VNET_DNS_CONTROL_HOST=m2 VNET_DNS_WORKER_HOSTS=m3,m5,m6 \
  python3 "$base/helpers/networking/VNET-002/live.py" "$output" | tee "$output/stages.jsonl"
python3 "$base/helpers/networking/VNET-002/live.py" replay "$output" | tee "$output/replay.jsonl"
```

- [Scenario trace](assets/VNET-002/six-machine-host-sampler/stages.jsonl)
- [Committed state snapshots](assets/VNET-002/six-machine-host-sampler/database.jsonl.gz)
- Authoritative answers from [m3](assets/VNET-002/six-machine-host-sampler/m3.jsonl.gz), [m5](assets/VNET-002/six-machine-host-sampler/m5.jsonl.gz), and [m6](assets/VNET-002/six-machine-host-sampler/m6.jsonl.gz)
- [Replay and two-owner control](assets/VNET-002/six-machine-host-sampler/replay.jsonl)

## Earlier fixture runs

The local candidate was `f28603f8c986beddb718dd0e1f5e03803b69aea42438a9a90533cbee97ddde1a`. Three replicas occupied distinct hosts at every settled scale-three release. The fixture had one worker-role machine and three controllers that could run workloads. Each machine ran an authorized observer that queried the local authoritative listener over UDP every 100 ms.

The run covered three healthy surges, a readiness failure and recovery in slot 2, scale down to two and back to three, loss and recovery of m3, and explicit app stop. It captured allocation IDs, addresses, generation, serving eligibility, view acknowledgements, and the declared slot in the workload environment. After scale up, slot 2 used a different address. The worker loss moved slot 1 from m3 to m4. The captured allocation states let the replay check service answers and slot answers against eligible serving owners, allowing for an update between separately issued queries.

| Observer | Authoritative answers compared | Answers with one eligible expected set | Timeouts |
|---|---:|---:|---:|
| m1 | 11,115 | 8,752 | 0 |
| m2 | 11,005 | 8,746 | 0 |
| m3 | 7,350 | 6,696 | 3,385 |
| m4 | 10,965 | 8,886 | 0 |

All 40,435 comparable answers agreed with the captured states. The maximum measured sampling gap was 101.182 ms. The stopped daemon accounted for the m3 timeouts. Its restarting resolver emitted 55 answers before the first receipt for a view after recovery. The replay checked their record cardinality and compared address sets once the new receipt was recorded. Adding a second address to slot 0 in a recorded answer made the checker reject it.

Earlier harness runs established that replacing replicas can change their hosts, deployment readiness can precede physical scale-down retirement, and a restarted resolver can answer before receiving a fresh view.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon
bash "$base/helpers/networking/prepare-image.sh"
output="$base/evidence/networking/assets/VNET-002"
python3 "$base/helpers/networking/VNET-002/live.py" "$output" | tee "$output/stages.jsonl"
python3 "$base/helpers/networking/VNET-002/live.py" replay "$output"
```

The worker-only rerun used candidate `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3` on the existing four Docker machines with the cached registry, fresh NCA state and /24 machine blocks. This avoided adding m5 and m6 after the earlier fixture reached its local machine boot capacity. Controller m1 held the only Raft vote. Workers m2, m3, and m4 were the only eligible workload hosts and each ran an authoritative DNS observer. The initial release and the third surge settled with one replica on each worker. The two intermediate releases each settled with two replicas sharing a worker.

The first worker-only run checked 29,830 answers. The m2 observer's pod retired during recovery, ending its trace 0.411 seconds before app stop. Only m3 and m4 captured empty answers after stop. The checker now requires a complete empty round from every observer after app stop.

The rerun reattached m2's sampler to its replacement observer. All three surges preserved slots 0 through 2 and their `NCA_SLOT` values. Slot 2 lost and recovered readiness, disappeared at scale two, and returned at `100.64.1.32` when scaled back to three. During the m2 outage, m3 and m4 each recorded 40 rounds with slot 2 withdrawn. Slot 2 moved to m3 at `100.64.2.21` and kept its index.

| Worker | Authoritative answers compared | Answers with one eligible expected set | Timeouts | Complete empty rounds after stop with the stopped view applied |
|---|---:|---:|---:|---:|
| m2 | 7,870 | 6,946 | 3,500 | 39 |
| m3 | 11,550 | 9,208 | 0 | 39 |
| m4 | 11,410 | 9,180 | 0 | 39 |

All 30,830 comparable answers agreed with the captured states. The stopped m2 daemon accounted for its timeouts. The checker verified cardinality for 75 m2 answers before a fresh view receipt and rejected an injected second owner for slot 0.

The m2 trace has a 5.042-second recovery gap between the last old-observer round, 0.345 seconds before the cluster recorded m2 active, and the first replacement-observer round, 4.697 seconds after that record. Its view acknowledgement stayed at index 985 throughout the gap. It issued no queries during controller indices 1004 and 1005 and the first part of 1006. Those controller snapshots kept the same three serving owners. The first replacement-observer round returned that serving set while the controller was still at 1006. The next recorded m2 acknowledgement was 1007 after app stop, followed by verified empty rounds. Both unaffected workers continued sampling throughout the gap. The maximum gap outside the observer replacement was 100.769 ms on m2, 101.062 ms on m3 and 100.848 ms on m4.

The DNS assertions passed for the observed rounds, including stop on every worker. The m2 interruption leaves the requested continuous 100 ms recovery coverage incomplete.

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
# Use the prepared four-machine fixture with no existing NCA enrollment.
bash "$base/helpers/networking/VNET-002/enroll-workers.sh"
bash "$base/helpers/networking/prepare-image.sh"
output=$(mktemp -d)
mkdir -p "$output"
VNET_DNS_CONTROL_HOST=m1 VNET_DNS_WORKER_HOSTS=m2,m3,m4 \
  python3 "$base/helpers/networking/VNET-002/live.py" "$output" | tee "$output/stages.jsonl"
python3 "$base/helpers/networking/VNET-002/live.py" replay "$output" | tee "$output/replay.jsonl"
```

- [Scenario trace](assets/VNET-002/stages.jsonl)
- [Committed state snapshots](assets/VNET-002/database.jsonl.gz)
- [Authoritative answers from m1](assets/VNET-002/m1.jsonl.gz), [m2](assets/VNET-002/m2.jsonl.gz), [m3](assets/VNET-002/m3.jsonl.gz), and [m4](assets/VNET-002/m4.jsonl.gz)
- [Replay and two-owner control](assets/VNET-002/replay.jsonl)
- [First worker-only scenario trace](assets/VNET-002/worker-only/stages.jsonl)
- [First worker-only committed state snapshots](assets/VNET-002/worker-only/database.jsonl.gz)
- First worker-only authoritative answers [m2](assets/VNET-002/worker-only/m2.jsonl.gz), [m3](assets/VNET-002/worker-only/m3.jsonl.gz), and [m4](assets/VNET-002/worker-only/m4.jsonl.gz)
- [First worker-only replay and two-owner control](assets/VNET-002/worker-only/replay.jsonl)
- [Reattached observer scenario trace](assets/VNET-002/worker-only-reattached/stages.jsonl)
- [Reattached observer committed state snapshots](assets/VNET-002/worker-only-reattached/database.jsonl.gz)
- Reattached observer run authoritative answers [m2](assets/VNET-002/worker-only-reattached/m2.jsonl.gz), [m3](assets/VNET-002/worker-only-reattached/m3.jsonl.gz), and [m4](assets/VNET-002/worker-only-reattached/m4.jsonl.gz)
- [Reattached observer replay and two-owner control](assets/VNET-002/worker-only-reattached/replay.jsonl)
