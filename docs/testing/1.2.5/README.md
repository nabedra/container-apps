# What 1.2.5 does to earlier records

`nca setup` replaces `nca install` and `nca init`, and `nca join` installs the daemon itself. On 2026-12-21 the owner had the records that name the old commands changed. [RUBRIC-FREEZE.sha256](../RUBRIC-FREEZE.sha256) was updated with them.

On a version before 1.2.5, read `nca setup` in these records as `nca install` followed by `nca init`. A verdict recorded for one of them describes the version it was observed on and stays where it is. Evidence, and the scripts that made it, were not edited.

## With the fixes of `backlog/1.2.2` merged in (2026-12-24)

PR #733 put the 27 fixes of `backlog/1.2.2` into `release/1.2.5` (`3a7b172c`), the one that counts a returning slot's local volume once among them. This is the newest look at each record below, one run each, and it stands before the verdicts further down, which are of `982a4fc9`. The owner limited the time, so not every record was run again. The checks ran on `57356e71` unless the row says otherwise; `c71c3127`, the head that was merged, differs from it only in what is proposed while a daemon older than 1.2.5 is in the cluster.

"Before" is the verdict on `982a4fc9`, and on `backlog/1.2.2` for the records of that branch.

| Record | Now | Before | What was seen |
|---|---|---|---|
| [VFAST-001](daemon/evidence/merged-fixes/VFAST-001.md) | PASS | FAIL | Half of the pods ready after 0.167 s (first deploy) and 0.140 s (one more pod), 95% after 0.191 s and 0.151 s; bounds 0.200 and 0.400 s. Measured on the AWS reference machine; the FAIL was measured on the laptop, so part of the gain may be the machine. |
| [VSTART-001](daemon/evidence/merged-fixes/VSTART-001.md) | PASS | PASS | 95% of pods ready within 0.191 s, against 1.000 s. |
| [VFAST-002](daemon/evidence/merged-fixes/VFAST-002.md) | PASS | PASS | 12 new pods ready in 0.761 s, no failed request. |
| [VFAST-003](daemon/evidence/merged-fixes/VFAST-003.md) | PARTIAL_PASS | PASS | With 1,000 apps at zero pods a pod starts as fast (1.05 times), the idle daemon uses 1.11 times the CPU (0.78 before) and 31.6 MB more. The 1.2.4 control was not run again. |
| [VFAST-005](daemon/evidence/merged-fixes/VFAST-005.md) | PARTIAL_PASS | PASS | 95% of pods got their first answer within 0.093 s of being ready (bound 0.3 s). The 1.2.4 control was not run again. |
| [VSET-001](daemon/evidence/merged-fixes/VSET-001.md) | PARTIAL_PASS | PASS | Every sentence held: `nca setup` took 1.6 s. The control had not finished when this was written (run 51484742592). |
| [VLINK-001](daemon/evidence/merged-fixes/VLINK-001.md) | PASS | PASS | Every sentence and the control. |
| [VLINK-002](daemon/evidence/merged-fixes/VLINK-002.md) | PASS | PASS | Same statuses direct and through the link. |
| [VLINK-003](daemon/evidence/merged-fixes/VLINK-003.md) | PASS | PASS | 390 compared pairs, none unequal. |
| [VLINK-004](daemon/evidence/merged-fixes/VLINK-004.md) | PASS | PASS | No call after the removal. |
| [VLINK-005](daemon/evidence/merged-fixes/VLINK-005.md) | PASS | PASS | The link came back after 2.6 to 15.6 s; none of 11,805 requests to the app failed. |
| [VLINK-006](daemon/evidence/merged-fixes/VLINK-006.md) | PASS | PASS | No violation; the control fails in every seed. |
| [VUSE-001](daemon/evidence/merged-fixes/VUSE-001.md) | PASS | PASS | Pod time equals the event log to the millisecond. |
| [VUSE-002](daemon/evidence/merged-fixes/VUSE-002.md) | PASS | PASS | Ten seeds, 257 lines, none false. |
| [VUSE-003](daemon/evidence/merged-fixes/VUSE-003.md) | PASS | PASS | 119 lines, none false. |
| [VZERO-001](daemon/evidence/merged-fixes/VZERO-001.md) | PASS | PASS | A request to an app at zero pods is answered in 0.4 to 0.8 s. |
| [VUPD-001](daemon/evidence/merged-fixes/VUPD-001.md) | PASS | PASS | 5 machines moved from 1.2.4 in 108 s, no failed request or deploy. On `c71c3127`. |
| [VUPD-005](daemon/evidence/merged-fixes/VUPD-005.md) | PASS | PASS | Six kills in the middle of an update, all recovered. On `c71c3127`. |
| [EDGE-003](daemon/evidence/merged-fixes/EDGE-003.md) | PASS | PASS | 258 of 258 assertions. |
| [REC-002](daemon/evidence/merged-fixes/REC-002.md) | PASS | PASS | As before, with the same 14 known comparisons that the check itself gets wrong. |
| [COR-305](daemon/evidence/merged-fixes/COR-305.md) | PASS | PASS | 23 of 23 expectations. |
| [COR-315](daemon/evidence/merged-fixes/COR-315.md) | PASS | PASS | 26 of 26. On `c71c3127`. |
| [FT-017](daemon/evidence/merged-fixes/FT-017.md) | PASS | PASS | A full disk and a restart: containers kept, no machine lost. |
| [COR-104](daemon/evidence/merged-fixes/COR-104.md) | PASS | PASS | 424 of 424 expectations. |
| [SEC-029](daemon/evidence/merged-fixes/SEC-029.md) | PASS | PASS | No success later than 5 s after a revocation, in 20 seeds and live. |
| [RES-303](daemon/evidence/merged-fixes/RES-303.md) | PASS | PASS | One controller killed; the run started 5.07 s later on another. |
| [COR-092](daemon/evidence/merged-fixes/COR-092.md) | PARTIAL_PASS | PASS | 24 of 24 checks; the control was not run. |
| [RES-301](daemon/evidence/merged-fixes/RES-301.md) | PARTIAL_PASS | PASS | Everything held but the 20 seeds on a live cluster, which a mistake of the check stopped. On `c71c3127`. |
| [COR-044](daemon/evidence/merged-fixes/COR-044.md) | PARTIAL_PASS | PASS | Live 19 of 19 and the control; the 1,000 in-process seeds gave no result. On `c71c3127`. |
| [COR-306](daemon/evidence/merged-fixes/COR-306.md) | PARTIAL_PASS | none | The live part and the control; no check exists for the in-process part. On `c71c3127`. |
| [COR-211](daemon/evidence/merged-fixes/COR-211.md) | PARTIAL_PASS | PARTIAL_PASS | As before: one status in 3,199 still said `ready` just after the container died. |
| [CON-013](daemon/evidence/merged-fixes/CON-013.md) | PARTIAL_PASS | PARTIAL_PASS | The same defect. This time it also showed once in the ordinary sequence: a container of a version replaced 0.74 s earlier started. The control was not run, because its patch no longer applies. |
| [COR-210](daemon/evidence/merged-fixes/COR-210.md) | PENDING | PASS | Every line of the check held and the first control failed; the second control was stopped by the time limit. |
| [PERF-001](daemon/evidence/merged-fixes/PERF-001.md) | FAIL | FAIL | Only the size was measured: 39,258,712 bytes (38,835,608 before), under 40 MB, about 0.53 times k3s against 0.5. |

**The volume that was counted twice** ([note](daemon/evidence/merged-fixes/local-volume-once.md)): a pod with a 50 GiB `local` volume on a machine with 90 GiB is ready 2.5 s after a stop and start and 0.6 s after a redeploy. On `982a4fc9` it is still pending after 40 s. The machine's free disk is reported as the same figure before and after, and an app that does not fit still waits.

**Not run on this build**, so their earlier verdicts are of the build before: VUPD-002, VUPD-003, VUPD-004, VLINK-007, FT-202, COR-007, IDM-001, EDGE-002, SEC-020, COR-004, COR-307, COR-310, COR-213, EDGE-018, RES-302, IDM-010 and COR-094. VNET-004 was not planned.

**CI** on `c71c3127` (run 51470861336): two usage-webhook tests failed under load and passed when run alone (51482498936). On `57356e71` two other tests did the same. `install-smoke` and `sdk-package` still use `nca install` and expect 1.2.4.

## Changed in meaning: check again on 1.2.5

Verdicts of 2026-12-23, on the commit that ships: `release/1.2.5` at `982a4fc9`, with the speed work merged.

| Record | What changed | On 1.2.5 | What was seen |
|---|---|---|---|
| COR-001 Install on a host with only Docker | There is no installed daemon without a cluster any more. `nca setup` installs, starts and creates. | FAIL | On `982a4fc9`, on a GitHub runner with only Docker, `nca setup` exits 1 after 0.08 s and leaves nothing behind: it needs the `wg` program. With `wireguard-tools` installed every item held within 1.8 s and the control was caught. VSET-001 and VLINK-001 ask for exactly this refusal, so COR-001 cannot pass before NCA sets WireGuard up itself ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/COR-001.md) |
| COR-004 Missing host prerequisites are refused by name | Two commands check the host, not three. A refused setup also writes no unit. | PASS | Every sentence observed on `982a4fc9`, the controls included, on GitHub runners: one job for each of the five items, with `setup` and with `join`. 12 of 12 commands were refused by name with nothing changed, and with the item back the machine was ready within 2.2 s. [Evidence](daemon/evidence/recheck/COR-004.md) |
| COR-007 Init creates a one-voter cluster | It starts from a machine without a daemon. | PASS | Every sentence of the pass criteria observed on `982a4fc9`, on a GitHub runner and on a machine container, with a control. The `503` just after ready that the earlier check saw is gone: 240 of 240 requests were answered. Two sentences of the specification are read in [readings](READINGS.md). [Evidence](daemon/evidence/recheck/COR-007.md) |
| COR-210 Rollout order follows the volume type | Changed on 2026-12-22, by the owner's decision: a rollout starts every new pod that fits at once, not one at a time. The 10 s a new pod must stay healthy, and stop-then-start for persistent volumes, are unchanged. | PASS | Every sentence observed on `982a4fc9`, both controls included, on GitHub runners, in-process (50 seeds for each kind of app) and live: never fewer ready pods than before, at most twice as many pods, every old pod stopped at least 10.04 s after its replacement was ready, and none of 987 requests failed. The volume of part (6) was declared `local`, because a `persistent` volume without a handler is refused ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/COR-210.md) |
| EDGE-003 Init or join on enrolled machine refused | `nca setup` is refused when it is given an option that describes a new cluster. Without one it is IDM-001's. | PASS | 258 assertions held at `982a4fc9` and the control failed on the cluster ID. Two command lines that the argument parser rejects name no cluster ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/EDGE-003.md) |
| IDM-001 nca setup run twice changes nothing | Was `nca install`. The second run also names the cluster. | PASS | Every sentence observed on `982a4fc9`, the controls included, with a GitHub runner as the host and on machine containers: 166 comparisons, none false. A machine that has updated itself, which has a second unit, was not run. [Evidence](daemon/evidence/recheck/IDM-001.md) |
| PERF-001 Binary size and install footprint | One command in place of two. On 2026-12-23, by the owner's decision, the bound on the binary went from 32 MiB to 40 MB. The bounds against k3s and Nomad are unchanged. | FAIL | On `982a4fc9`, on a GitHub runner: the binary is 38,835,608 bytes, under the new bound of 40 MB, and 0.29 times Nomad's. It is 0.52 times k3s's against 0.5; on a stock host `nca setup` needs `wireguard-tools`; and an installed cluster uses 0.73 times the disk of k3s when its node is Ready (0.21 once k3s runs its system pods). The runner was Ubuntu 26.04, not the 24.04 the record names. [Evidence](daemon/evidence/recheck/PERF-001.md) |
| REC-002 Binary replaced in place keeps workloads and state | `nca restart` follows the new binary, not `nca install`. | PASS | Every sentence of the pass criteria observed at `982a4fc9`, the control included: each daemon was back after 0.5 s with the same containers, and the first write was accepted at the first try. The new binary writes its version into the machine's record ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/REC-002.md) |
| SEC-020 Foreign host firewall rules left intact | One command in place of two. | PASS | Every sentence observed on `982a4fc9`, the controls included, on GitHub runners: 133 of 133 checks on a live cluster and 70 of 70 on the runner itself, which the earlier check had left out. An operator's rule that reads like NCA's own now stays where it is. [Evidence](daemon/evidence/recheck/SEC-020.md) |

## Not changed, and checked again because the speed work touches what they observe

The speed work changed how pods start, how a rollout goes, how state is kept and how the network is set up. These records were checked once on the commit that ships, `release/1.2.5` at `982a4fc9`. Their texts are as they were.

| Record | On 1.2.5 | What was seen |
|---|---|---|
| COR-211 Deployment status belongs to its own generation | PARTIAL_PASS | On a live cluster of 3 machines on a GitHub runner, (a) to (d), (f) and the control were as the record says: a version that never gets ready is reported failed after 602 s, and a replaced deploy is told so within 0.97 s. (e) asks for zero violations and had one in 3,226 `ready` answers: a status read 4 ms after a container died still said `ready`. The record names an in-process cluster for (a) to (e); its fake runtime cannot show that an exit is seen at once, so they were not run there ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/COR-211.md) |
| FT-202 A failed rollout halts with old pods serving and no rollback | PARTIAL_PASS | On GitHub runners, in-process and live, with both controls caught. One sentence is false as written: "at most 1 new pod exists". A failing rollout of 3 pods had 3 new pods until it was reported failed, which is what COR-210, as the owner changed it on 2026-12-22, makes every rollout do. The old pods kept serving: 720 of 720 requests answered, `failed` after 603 s, and a working version ready 14 s after its deploy. Whether this record follows COR-210 is the owner's decision ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/FT-202.md) |
| CON-013 Only the current generation starts at its digest | PARTIAL_PASS | On GitHub runners the pass criteria held, in 50 simulated seeds (1,007 containers) and live (30 containers), and the control failed. Three rounds added beside them showed the specification false in one case: when the first start of a pod fails, the daemon starts it another way without reading its view again, and a container of a version that had just been replaced ran for about 50 ms. Not fixed ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/CON-013.md) |
| EDGE-002 Two-machine cluster uses both machines | PASS | Every sentence observed, on a GitHub runner: 1 and 1 pods at `scale=2`, 2 and 2 at `scale=4`, ready in 0.5 s; 8 of 8 writes through the second machine succeed and show in the next read through either machine. The control fails by putting every pod on the first machine; it leaves none pending, as in the earlier check. [Evidence](daemon/evidence/recheck/EDGE-002.md) |
| EDGE-018 Zero pods and back | PASS | Every sentence observed, both controls included, on a GitHub runner: no container 31.9 s after `scale=0`, CPU and memory released, the route answers `503`, no DNS address; back at 2, the same slots on their volumes' machines read their own data after 1.0 s. The earlier check's script also wanted the DNS lookup to fail; 1.2.5 answers it with no address, which is what the record says. [Evidence](daemon/evidence/recheck/EDGE-018.md) |
| VZERO-001 A request to an app with zero pods starts one pod and is served by it | PASS | Every sentence observed, the control included, on a GitHub runner: a request to an app at zero pods is answered in 0.6 to 0.7 s (6 to 12 s in 1.2.2). One step was run again after a fault of the check itself. [Evidence](daemon/evidence/recheck/VZERO-001.md) |
| VUSE-001 Records carry exact usage and every label | PASS | Every sentence observed, the control included, on a GitHub runner, in-process and on 3 Docker machines: pod time in the records equals the event log to the millisecond. [Evidence](daemon/evidence/recheck/VUSE-001.md) |
| VUSE-002 Every record is delivered at least once and counted once | PASS | Every sentence observed, the control included, on a GitHub runner: 10 seeds with about 30% of deliveries failing and the leader killed twice; no record missing, none counted twice. [Evidence](daemon/evidence/recheck/VUSE-002.md) |
| VUSE-003 A receiver that is down widens records and storage does not grow with time | PASS | Every sentence observed, the control included, on a GitHub runner: 577 samples of the stored rows over a 30-window outage, none different. [Evidence](daemon/evidence/recheck/VUSE-003.md) |
| COR-305 Machine cloud fields and labels come from their documented sources | PASS | Every sentence observed, the control included, on the laptop: 23 of 23 expectations for Hetzner, AWS, GCP, Azure and a machine on no cloud. Each fake metadata service was reached through the setting `metadata_url` ([readings](READINGS.md)); a machine on a real cloud asking by itself was not observed. No check of this record existed before. [Evidence](daemon/evidence/recheck/COR-305.md) |

## Changed in name only

COO-019, COR-008, COR-009, COR-011, COR-070, COR-201, EDGE-001, EDGE-004, EDGE-030, EDGE-031, PERF-004, PERF-024, REC-026, REC-027, REC-028, SEC-017, SEC-032 and PYCOR-024. PERF-004 also says that its image holds the systemd unit, so that it still times the command alone.
