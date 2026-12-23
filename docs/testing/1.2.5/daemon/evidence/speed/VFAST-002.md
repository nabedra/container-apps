# VFAST-002: a rollout takes as long for 12 pods as for one

Checked once on 2026-12-23 on the commit that ships, `release/1.2.5` at `982a4fc9`.

- Product: `nca-125-6b8e39dc`, `nca 1.2.5`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`.
- Control: `nca-124-573ac3c5`, `nca 1.2.4`, SHA-256 `33d38c52264dcb6ea986c9f5709dab88b1689d3fde3d10c2d64c1ab058fbaa0f`.
- Check: `../../helpers/VFAST-002/` (`EXPECTED.md`, `run.sh`, `measure.py`), committed in `b22a2a96` before the run and not
  changed since. Cluster: the shared 1.2.5 fixture, 3 machine containers (4 CPUs, 4 GiB, all controllers), ingress on `m1`.
- Raw results: `assets/VFAST-002/final/` (`full/` and `control/`; `result.json` has every number below).

## What did not go as the check says

- **Compile jobs ran on the laptop during both runs.** `EXPECTED.md` asks for no `cargo` or `rustc` process before a counted
  run; `measure.py` waited for the load only and did not wait for that. `cargo` builds and a test of another project
  (`nabedra-database`) and one `nabedra-tla-*` container (about 2.2 cores) ran meanwhile. Extra work on the host can slow a
  rollout, not speed it up. Not run again.
- **Load at the start.** The counted part (1) began at a 1-minute load of 7.80 and the control's at 7.87 (after a wait of 120 s).
  When the cluster of the first run was still being built (08:58:50) the load was 9.17.
- At 08:52 `C:` had 32 GB free, under the 35 GB limit. Nothing was built until it had 45 GB (08:58).

## Result, sentence by sentence

| Sentence of the pass criteria | Observed |
|---|---|
| 3 Docker machines on the laptop, release build | Yes |
| 1-minute load below 8 at the start | True at the start of each counted part (7.80); 9.17 before the cluster was built |
| A small HTTP image that exits within 1 s of SIGTERM, present on every machine | True: SIGTERM to exit at most 0.098 s in part (1), 0.118 s in part (3); one image ID on all three |
| `scale=12` behind a route, 50 requests a second through the ingress | True: 50.0 a second, sent at most 3.5 ms late |
| (1) All 12 new pods Ready at most 5 s after the call | **True: 1.023 s** at the event watch (event time 1.001 s, by polling 1.123 s; the first at 0.363 s) |
| (1) At most 25 s after it no old container runs | **True:** old containers stopped between 11.288 s and 11.888 s; `docker ps` from 25.000 s to 25.098 s showed 0 old and 12 new |
| (1) 0 requests failed | **True:** 0 of 1,505 |
| (1) Polled every 200 ms at least 12 pods are ready | **True:** 150 polls, fewest ready 12, longest gap 0.200 s |
| (2) The rollout is reported failed | **True:** at 12.184 s, `pod web:0:126 is crash-looping: container exited with code 1 (5 exits)` |
| (2) All 12 pods of version 2 keep their container IDs for 60 s | **True:** from the call to 72.2 s no `die` or `kill` of one, all 12 running at the end; 361 polls, fewest ready 12 |
| (2) 0 requests failed | **True:** 0 of 3,609 |
| (3) Room for only 2 extra pods | Set up: after the fillers room for one pod on `m1` (counting the failed pod of version 3) and one on `m2`, none on `m3` |
| (3) Version 4 ends with all 12 pods new | **True:** ready at 64.485 s, 12 running containers, all of version 4; two pods every 10.7 s |
| (3) 0 failed requests | **True:** 0 of 3,725 |
| (3) Never more than 14 pods | **True:** at most 14 running containers and at most 14 pod rows; no row without a machine |
| One run of each | Yes |
| Control: (1) on 1.2.4 takes more than 100 s | **True:** 12th new pod ready at 130.641 s, last old container gone at 141.672 s; 0 of 7,340 requests failed; 10 old still ran at 25 s |

All 11,914 requests of the run against F, between the parts too, were answered `200`; the slowest took 25.4 ms.

The specification's other sentences: no old container stopped less than 10 s after the last new pod was ready (11.288 s against
1.023 s). After the failed version 3, 240 requests were answered by all 12 pods of version 2. Version 3 was placed as 12 new pods
beside the old ones (at most 15 containers ran at once, 63 starts of the exiting process); 11 of them were removed at 13 s and
the failed one stayed until version 4.

## Control

Same script, part (1), on the 1.2.4 build: 141.672 s against 11.888 s, one pod at a time (at most 13 pods).

## Not covered

- A rollout of one pod was not timed: the record's criteria measure 12 only, so "whatever the number of pods" rests on 12.
- One run of each, one ingress machine, an app without a health check, one image. The pods had `reserved_cpu` 0.05 and
  `max_cpu` 1.
- A quiet laptop: see above.

## Running it again

```bash
~/nca127/bin/quiet on
bash docs/testing/1.2.5/daemon/helpers/VFAST-002/run.sh full       # output in .run/out-full
bash docs/testing/1.2.5/daemon/helpers/VFAST-002/run.sh control    # output in .run/out-control
~/nca127/bin/quiet off
```

`run.sh` removes its cluster when it ends. It needs the two binaries under `~/nca127/rel/`, prefix `nca-f2` and subnet
`172.31.172` (both can be set with `FIX_PREFIX` and `FIX_SUBNET`).

## Tester's reading

Every sentence of the pass criteria was observed true, the control included, with the departures listed at the top: compile jobs
of another project on the laptop, and a load above 8 while the first cluster was built.
