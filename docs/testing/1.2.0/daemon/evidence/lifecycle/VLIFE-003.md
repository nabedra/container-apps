# VLIFE-003 runtime expiry through controller outage and worker isolation

**PASS on candidate `cdbd3793` on 2026-12-12.** Both outage and extension trials passed with the patched release. Each negative control failed its corresponding expiry assertion.

## Patched release candidate

Both full fixture trials passed on candidate `cdbd37939e74843e800c3d74e7689b0a6d1ed71d55c7da1678cc649ab54e5d5b` on 2026-12-12. Neither ingress delivered a request to a replica after its SIGTERM. While the m2 daemon was stopped, its ingress returned 503 on all 106 finite-app requests between confirmed quorum loss and the first SIGTERM. The unlimited app on m5 returned HTTP 200 with its marker on all 51 probes through the same stopped controller's ingress. [Patched baseline trace](assets/VLIFE-003/patched-baseline.jsonl.gz)

| Trial | m3 SIGTERM after cached deadline | One `max_runtime` stop observed after | SIGTERM to SIGKILL across workers | Reconciled after m3 rejoined | Watched with zero replacements |
|---|---:|---|---:|---:|---:|
| Quorum outage | 5.068 s | 0.009 s after observed quorum restoration | 10.018–10.024 s | 3.326 s | 60.195 s |
| Deadline extension | 5.025 s | 0.759 s after the extended deadline | 10.020–10.021 s | 4.246 s | 60.204 s |

The quorum deadline was 16:07:33.410 UTC. Both voters were down 10.862 s before that deadline and the new leader on m1 restored quorum 12.930 s after it. In the extension trial, m3 started shutting down against its cached 16:10:17.551 UTC deadline. The two connected workers served through the extended 16:10:46.551 UTC deadline. All six finite-app processes exited with code 137. Both trials preserved the prior declaration, scale policy and local volume identities. Explicit start reread all six original volume sentinel hashes. [Patched baseline trace](assets/VLIFE-003/patched-baseline.jsonl.gz)

## Negative controls and fixture restoration

- Skipping the local deadline scan and `view::expired` for the worker-control app left the disconnected m3 process running 10.351 s after its cached deadline, with zero SIGTERM observations. The connected extension assertions still passed. [Worker control trace](assets/VLIFE-003/controls.jsonl.gz)
- Suppressing the recovery sweep for the recovery-control app left the app `ready` with zero `app.stopped` events 2.004 s after quorum returned. The worker's cached deadline assertion passed. An earlier setup timed out on a follower declaration read before the outage. The standalone repeat omitted that read, which the positive trials use for the retention comparison. [Setup timeout and worker trace](assets/VLIFE-003/controls.jsonl.gz) · [Recovery control repeat](assets/VLIFE-003/recovery-control-repeat.jsonl.gz)
- The controls used a temporary source copy of the patched candidate with changes scoped to the two control app names. The patched release was restored on all six hosts. The fixture had six active machines, a three-voter quorum and m3 on its original bridge address. [Control build and source changes](assets/VLIFE-003/control-build.txt) · [Fixture verification](assets/VLIFE-003/fixture-restored.txt)

## Original release candidate

Candidate `b900a9dc36d3fa299101596c42ec8afce758816ebad9f2d83c271b438c817365` failed traffic withdrawal during quorum loss on 2026-12-12. Caddy on m1 continued routing after the m1 daemon stopped. It delivered 11 requests to each connected replica after SIGTERM, with the last successes 9.668 s after SIGTERM on m5 and 9.809 s after SIGTERM on m6. The surviving ingress m2 returned 503 before those signals. [Original candidate trace](assets/VLIFE-003/b900-baseline.jsonl.gz)

The quorum deadline was 15:57:14.624 UTC. Both voters were down 11.705 s before that deadline. The new leader on m2 restored quorum 14.405 s after the deadline and the test observed one `max_runtime` stop 0.093 s after restoration. Disconnected m3 acted 5.067 s after its cached deadline. All three SIGTERM-to-SIGKILL intervals were 10.030–10.048 s and each Docker exit had code 137. Reconciliation took 1.491 s after healing m3. The declaration, scale policy and volume identities persisted. During 60.203 s of observation there were no replacements. Explicit start reread all three original sentinel hashes. [Original candidate trace](assets/VLIFE-003/b900-baseline.jsonl.gz)

The extension trial passed all ten assertions. Disconnected m3 received SIGTERM 5.022 s after the original deadline while m5 and m6 continued serving through the extended deadline. The cluster stopped once with reason `max_runtime` 0.902 s after the extended deadline. Neither ingress served those replicas after SIGTERM. SIGKILL followed SIGTERM after 10.021–10.067 s. Reconciliation took 5.024 s after healing, and no replacement appeared during the 60.167 s observation. Explicit start reread each original sentinel. [Original candidate trace](assets/VLIFE-003/b900-baseline.jsonl.gz)

An earlier run reached the expiry checks but stopped during container reconciliation because `docker ps -q` suppressed the allocation label in the observer output. The recorded repeat reads the allocation label and container ID together.

## Fixture and reproduction

The WSL Docker fixture uses m1, m2 and m4 as Raft voters, m1 and m2 as ingress, and m3, m5 and m6 as workers. Each finite-runtime app has three replicas and three local volume sentinels. The leader timer runs every second and the worker reconciler every five seconds. Each machine's UTC clock fell within the WSL observer's UTC bracket, with maximum widths of 79.987 ms on b900 and 96.562 ms on the patched baseline. The candidate builds used base commit `9b8f5b27d9ca80310ed6fdea6bd239395b627466` plus the 1.2.0 changes. The test image digest was `sha256:6d824eb558279f07e66371a0bafe655b39d260f6a44e9472aa74654b6d93ddd8`.

The test disconnects only `nca-v3check-m3` from the dedicated `nca-v3check-net` Docker bridge and confirms no attachments remain. The observer reads m3's local view, Docker events and process logs through `docker exec` while it is disconnected. The test reconnects it to the same bridge at `172.31.238.13`. UTC deadlines are converted to monotonic time with the recorded clock anchor. The traces include controller and worker journals, every traffic request, process and Docker signal timings, and the original and reopened volume hashes. [Expiry observer](../../helpers/lifecycle/VLIFE-003/expiry.py) · [Local fixture](../../helpers/shared/README.md)

Run in WSL from the repository root with the initial four-machine fixture on the candidate binary and the cached `python:3.11` image available.

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238 PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon/helpers
helper="$base/lifecycle/VLIFE-003"
work=/tmp/nca-v3check
export PYTHONPATH="sdk/python/src:$base/coordination:$base/resource_management/VPOD-006"

repository="$(docker port nca-v3check-registry 5000/tcp)/live/python:3.11"
docker tag python:3.11 "$repository"
docker push "$repository"
bash "$base/networking/VNET-002/add-workers.sh"
docker exec nca-v3check-m3 docker pull 172.31.238.29:5000/live/python:3.11

python3 "$helper/expiry.py" "$work/vlife003-baseline.jsonl.gz" --always-on

stage=$(mktemp -d /var/tmp/vlife003-control.XXXXXX)
VLIFE_BUILD_CACHE="${HOME}/.cache/nca120-cargo" bash "$helper/build-control.sh" "$stage"
(
  trap 'bash "$helper/install-bin.sh" "$work/nca" m1 m2 m4 m3' EXIT
  bash "$helper/install-bin.sh" "$stage/target/release/nca" m1 m2 m4 m3
  python3 "$helper/expiry.py" "$work/vlife003-controls.jsonl.gz" --case controls
)
bash "$base/networking/VNET-002/add-workers.sh"
```

The earlier SDK smoke shortened a portless app's runtime below its elapsed duration through a follower. It observed `stopped` with reason `max_runtime`, rejected an override on the stopped activation, and started a new activation with one ready replica. [SDK smoke evidence](VLIFE-001.md)
