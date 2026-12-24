# VNET-003 on the corrected 1.2.6 rollout candidate

**PASS**, 2026-12-24. The counted recheck passed every criterion, including the removal control.
[Frozen VNET-003 rubric](../../../1.2.0/daemon/rubrics/networking.csv) ·
[1.2.0 evidence](../../../1.2.0/daemon/evidence/networking/VNET-003.md)

The test commit was `0fd97afe0d76cec84b36d80cf70103fcea797f96`, a merge of
`b768847ae044252954866b7464f944db367585cf` and the corrected PR head
`6c7c8590dd5b7fe8e8bf6ddc88ade1952a120bae`. Its daemon tree was
`2b8dced1fbc37e0dc6a4566c4b8cd60af1919f02`. The unpatched NCA binary SHA-256 was
`14edcd0c2f597b45dbfd5dbf923322774ae84299efc06440ed4159ababeba0ec`, verified in the cache
before launch and on the host. [PR #804](https://github.com/nabedra/container-apps/pull/804) ·
[GitHub binary build](https://github.com/nabedra/container-apps/actions/runs/51586887040)

AWS launched one dedicated `m7i.2xlarge` at 14:23:56 UTC. The runner collected the result
at 14:39:09 UTC and reported kernel `7.0.0-1021-aws`, 8 CPUs and 30 GB of memory. It ran
three active systemd containers with 2 CPUs and 3 GiB each. Only m1 and m2 had ingress
enabled. The fixture preloaded the same Python image on all three machines, digest
`sha256:868a6a1e674d0095a1d8b8c1521a647d7fe811ce10f30a25cad6ab056e921411`, and reserved
0.15 CPU and 32 MiB for each replica, leaving room for all three surge replicas.

| Criterion | Observation |
|---|---|
| 1. Domain and path dispatch | All 200 requests reached the expected app and preserved the original path, 20 per path on each ingress. The root app answered `/`, `/about` and `/apix`. The API app answered `/api` and `/api/v1/items`. An unconfigured domain returned 404 on both ingresses. All 20 connections to m3 were refused and its port 80 listener inventory was empty. |
| 2. Three rollouts at 50 requests/s per ingress | All 5,212 requests succeeded. Each stream started before the deploy, covered readiness and retirement of the old containers, and continued for three seconds after retirement. Both releases answered on each ingress in every rollout. |
| 3. Readiness withdrawal and liveness replacement | Slot 0 returned HTTP 503 to the readiness probe and left the ready fleet with the same process start time and restart count. From 20 s after the readiness fault until the liveness fault, zero of 42 requests per ingress reached the withdrawn backend. The liveness probe returned HTTP 503. A ready process for the same slot with a new start time was observed 50.15 s after liveness fault injection. All 1,610 requests served during the probe phase succeeded. |
| 4. Always-unready release | The check observed placement and a 503 readiness probe for revision 5. The deployment reached `failed` 602.210 s after the first placement, within the 630 s limit. The same three release 3 pods stayed ready, with their original processes, and served all 6,076 requests. The stored app declaration and latest history entry still identified the bad revision. |
| 5. Per-backend request trace | The closed trace held 13,160 request rows with ingress, path, timing, outcome and the backend of each successful response. It covered both active ingresses for the routing and traffic phases and recorded the refusals on m3. The stage trace records counts and backend replies for each continuous stream. |
| 6. Removal control | Stopping the API app left zero ready API pods and zero running API containers. All 20 API requests to each ingress returned HTTP 503. The independent root route still responded on both ingresses. |

| Rollout | Requests on m1 / m2 | Failures | Largest scheduled-to-send delay |
|---|---:|---:|---:|
| 0 to 1 | 860 / 860 | 0 | 1.958 ms |
| 1 to 2 | 860 / 860 | 0 | 1.090 ms |
| 2 to 3 | 886 / 886 | 0 | 0.963 ms |

## Command and evidence

Run from the root of the harness checkout at `7dd29dcde`, with the restricted `nca-test`
AWS profile. The runner selected the pinned VNET-003 helper and had a 40-minute allowance.

    AWS_PROFILE=nca-test scripts/aws/check run VNET-003 --ref 0fd97afe0d76cec84b36d80cf70103fcea797f96 --out .run/vnet003-final-0fd97afe0/results

The published trace keeps send and response times in nanoseconds. Backend names are replaced by
stable aliases, and the trace keeps only the fixture response fields used for the verdict.
[Stage trace](assets/VNET-003/stages.jsonl) ·
[Per-request trace](assets/VNET-003/requests.tsv.xz) ·
[Per-ingress and per-backend counts](assets/VNET-003/trace-summary.json) ·
[Fixture and criteria](../../../1.2.6/daemon/helpers/VNET-003/EXPECTED.md)
