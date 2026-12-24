# A pod that returns to its own local volume is charged for it once

Not a rubric record: the live case of the fix of PR #732, on `merge/fixes-into-125`.

**Run.** [51471220181](https://github.com/nabedra/container-apps/actions/runs/51471220181), GitHub runner (4 CPUs, 16 GB). Product `c71c3127`, `nca 1.2.5`, sha256 `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a`. Control: a **debug** build of `982a4fc9` (`release/1.2.5`), sha256 `ea281651252f7e73547f72fa760525636b1d90ddb19016776300f7c82392ecca`, made in the same job. Each on a cluster of its own (RES-301's `up.sh` without its NFS server): `m3` has 96,636,764,160 bytes (90 GiB) of allocatable disk. It ran beside RES-301's seeds 50 to 99 on the same runner.

**Check.** `helpers/local-volume-once/check.py`. Each step on a freshly deployed app, `scale=1`, one 50Gi `local` volume.

| Step | Product: ready after | Control |
|---|---|---|
| stop, then start | 2.47 s | still pending at 40 s |
| redeploy | 0.64 s | still pending at 40 s |
| redeploy while stopped, then start | 0.63 s | still pending at 40 s |

- **Available disk before and after** is 42,949,672,960 bytes in all three steps (allocated 53,687,091,200), also while stopped. Observed on both builds.
- **Same volume:** the marker file written before the step is read after it.
- **Control message:** `no room on machine ..., which holds its local volume: needs 0.05 CPU, 32Mi memory, 50Gi disk`.
- **Nothing is let onto a machine without room (product):** while the app is stopped another app with a 50Gi volume stays `pending` with no container; a new 45Gi volume added to the running slot stays `pending` for 20 s (`needs ... 45Gi disk`). Both hold on the control too (it says 95Gi).

Result: product 13 of 13; control 3 failed, the three ready lines, as expected.

**Rerun.**

    gh workflow run record.yml -f record=RES-301 -f ref=merge/fixes-into-125 -f command='git fetch -q --depth=1 origin evidence/r125-vol && git checkout FETCH_HEAD -- docs/testing/1.2.5/daemon/helpers && . docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh && bash docs/testing/1.2.5/daemon/helpers/local-volume-once/job.sh "$RECORD_OUT"'
