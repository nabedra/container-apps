# Regression look at passed records after the fixes of 2026-12-23

This is not an attempt at any record and changes no verdict. The committed checks of records that already pass were run again, unchanged, on the product with PRs #720 to #725 and #727: `203d455a`, `nca 1.2.3`, binary sha256 `d2cfa0d59e2f59ca12df4f017281147eae74fc9e2c585984326d0efa42fcd7b8` (the same in every run that recorded it). All runs were made on GitHub runners (4 CPUs, 16 GB). No negative control was run. Small raw results are in `assets/regression-2026-12-23/`; the full logs and journals are the runs' artifacts.

"Earlier" is the record's own evidence note.

| Record | What ran | Run | Passed and failed | Against the earlier numbers |
|---|---|---|---|---|
| COR-044 | Live part (run of `c882b22e`, before #727, which changes only CLI text) | [51406758123](https://github.com/nabedra/container-apps/actions/runs/51406758123) | 19 of 19 checks; every step of the job succeeded | Not compared again |
| COR-302 | 20 seeds with `--wave 8 --scrape-wave 4`, then the scraped part with `--scrape-wave 2` | [51418717756](https://github.com/nabedra/container-apps/actions/runs/51418717756) | Both exit 0: 560 episodes, 865 evaluations, 0 mismatches; scraped part 20 of 20 | Same counts, same chain lengths, 4,246 pushes with none refused. Scrapes per 9 s window: first pass 2 to 3 (was 1 to 3), second 3 to 5 (same) |
| COR-315 | `run.sh product` | [51418724417](https://github.com/nabedra/container-apps/actions/runs/51418724417) | 24 of 26; both failures are the raw device read of `f2` | See below |
| COR-315 | The same, with the block device's cache flushed before each raw read (diagnosis) | [51421480301](https://github.com/nabedra/container-apps/actions/runs/51421480301) | 26 of 26 | Allocated disk 1, 2, 3 GiB exactly (same, so #722 changed nothing here); pod `df` 1.93 and 2.92 GiB within 0.2 s; writer's largest gap 0.26 s (same) |
| SEC-302 | Main run (8 attempts), then the timing part (30 keys) | [51418731303](https://github.com/nabedra/container-apps/actions/runs/51418731303) | Main: all lines ok but the two `E3` lines (timeout, cancel) that `check.py` cannot time, as before; `after_the_fact.py` puts both refusals about 5 s before `die`. Scan: 0 hits. Timing: T1 to T5 all held | 201 and 403 in 8 of 8 and 30 of 30. Largest die to first 401: exit 0 1.13 s (1.12), exit 1 1.07 s (1.00), `docker kill` 1.06 s (2.71). T5 failed for one key before and for none now. The exact-value scan of the timing files, missed before, found nothing. Timeout: refused 0.10 s after the first kill event (was 0.04 s before it) |
| REC-018 | Cases 1, 2 and 3 | [51418739709](https://github.com/nabedra/container-apps/actions/runs/51418739709) | 34 of 36 check lines. False: case 2, checks 6 and 10, not observable because the stale containers were already stopped at boot, as before | Containers gone after the heal: 31.3, 0.7 and 38.8 s (38.8, 4.2, 37.4; bound 65). First answered poll: 0.5, 0.7 and 7.2 s (7.7, 1.8, 6.4). Case 2's DNS check now observes stale answers and holds (last one 2.4 s after the view change) |
| FT-022 | `run.py --leader-method follower-first` | [51418745465](https://github.com/nabedra/container-apps/actions/runs/51418745465) | Every check holds but "leader changed machine", false as in both earlier runs; the job is red for that line | Cut held 188 s; old copies listed in 94 of 94 samples; committed allocations 0 violations; old copies gone 5.6 s after the lift (8.0, 3.5) |
| PYFT-001 | `check.py`, all parts | [51418752706](https://github.com/nabedra/container-apps/actions/runs/51418752706) | 176 checks, 0 failed | 30 of 30 writes succeeded at the first call, none raised. 15 needed a second attempt after `504 unknown_outcome` (was 8). Firewall: writes 6.0 to 6.1 s (3.1 to 14.9). `apps.list`: 0 errors, longest 3.9 s (10.6). New leader seen after 3.5 to 4.0 s (3.0 to 5.5). Stopped attached controller 7.8 to 8.6 s; frozen one still 150 s |

## What the failures are

**COR-315.** In the first run `f2` had the expected sha256 in the pod and at the mount, but another one (`a8c1f5f9...`, the same both times) when read with `debugfs` from `/dev/loop0`. The other 24 checks held and the four journals hold no error about it. The pod and mount reads can come from the file system's cache, so they do not show what is on the device; the raw read goes through the block device's own cache, which can still hold blocks read ahead before `f2` was written. The second run flushes that cache before each raw read, and everything held. The shim's own "before flush" value does not show a stale read, because the flush for `f1` comes before `f2` is read. So a stale cache in the observer is the likely cause and is not proven. Today's change to `machine/volumes.rs` (#721) only touches which ephemeral directories are removed, not how a volume is formatted, mounted or grown. The handler's one `ValidationError` at the end of part A is also in the earlier run's data.

**FT-022.** `m1` won every election again (terms 2 to 10 in its journal, then 123 after the lift; none on `m2` or `m3`). The product behaves as before.

**Differences in times** (PYFT-001, REC-018, the SEC-302 timeout) are all inside the records' bounds. #725 changed peer connections and which voter a machine asks, so it is the likely source; this was not traced in the journals.

## What a runner needed

- `apparmor_parser -R /etc/apparmor.d/wg`, so that the overlay comes up (no journal has `wg could not`).
- COR-315 ended with exit 2 before because `run.sh` uses `~/nca123/rel/nca-99c364ed` when `NCA_BIN` is not set; no such file is on a runner, and `enroll` stops at it without a message. Also: loop device nodes made before the machines start, and `/mnt/c` bound to the home directory for the check's free-space guard.
- SEC-302 names `nca-acee3f27` in its scripts: a link to the built binary. Its assets folder is a link into the output folder. Its main run exits 1 but the job stays green.
- REC-018 tags its Python image by the laptop's image ID: the same digest is pulled and tagged with that name.
- PYFT-001: `check.py` directly, since `run.sh` also runs the control and removes the cluster before the journals are collected.

## Commands

All with `gh workflow run record.yml -f record=<ID> -f ref=pp/regression -f command='...'`. The COR-315 diagnosis line has single quotes inside, so pass it as `-f command="$(cat FILE)"`.

COR-302:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-bl-cor302 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t6; H=docs/testing/1.2.2-backlog/helpers/COR-302; bash $H/up.sh; bash $H/run.sh "$RECORD_OUT/p" --tag p --wave 8 --scrape-wave 4; bash $H/run.sh "$RECORD_OUT/q" --tag q --only a1 --scrape-wave 2

COR-315:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; for i in $(seq 0 63); do [ -e /dev/loop$i ] || sudo mknod /dev/loop$i b 7 $i; done; sudo mkdir -p /mnt/c; sudo mount --bind "$HOME" /mnt/c; export LIVE_PREFIX=nca-bl-cor315 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=$(cat ~/nca123/rel/CURRENT); KEEP=1 bash docs/testing/1.2.2-backlog/helpers/COR-315/run.sh product "$RECORD_OUT"

COR-315, diagnosis:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; for i in $(seq 0 63); do [ -e /dev/loop$i ] || sudo mknod /dev/loop$i b 7 $i; done; sudo mkdir -p /mnt/c; sudo mount --bind "$HOME" /mnt/c; export LIVE_PREFIX=nca-bl-cor315 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=$(cat ~/nca123/rel/CURRENT); ~/nca123/bin/live prepare; ~/nca123/bin/live enroll; printf '%s\n' '#!/bin/sh' 'for dev; do :; done' 'before=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'blockdev --flushbufs "$dev"' 'after=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'echo "$3 before-flush=$before after-flush=$after" >>/root/debugfs-flush.log' 'exec /usr/sbin/debugfs "$@"' >/tmp/debugfs-shim; chmod 755 /tmp/debugfs-shim; for m in m1 m2 m3 m4; do docker exec $LIVE_PREFIX-$m sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null'; docker cp /tmp/debugfs-shim $LIVE_PREFIX-$m:/usr/local/bin/debugfs; done; rc=0; KEEP=1 REUSE=1 bash docs/testing/1.2.2-backlog/helpers/COR-315/run.sh product "$RECORD_OUT" || rc=$?; for m in m1 m2 m3 m4; do docker exec $LIVE_PREFIX-$m cat /root/debugfs-flush.log 2>/dev/null | sed "s/^/$m /"; done | tee "$RECORD_OUT/debugfs-flush.txt"; exit $rc

SEC-302:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-bl-sec302 LIVE_SUBNET_PREFIX=172.31.236 LIVE_CLONE=t2; ln -s "$(cat ~/nca123/rel/CURRENT)" ~/nca123/rel/nca-acee3f27; H=docs/testing/1.2.2-backlog/helpers/SEC-302; A=docs/testing/1.2.2-backlog/evidence/assets/SEC-302/rerun; rm -rf $A; mkdir -p "$RECORD_OUT/sec302"; ln -s "$RECORD_OUT/sec302" $A; bash $H/run.sh up product; S=$(date +%s); bash $H/run.sh run product; python3 -B $H/after_the_fact.py $A/product/attempts.json $A/product/after-the-fact.json $S || echo after_the_fact failed; mkdir -p $A/product/journals; for m in m1 m2 m3; do docker exec $LIVE_PREFIX-$m journalctl -u nca --no-pager -n 3000 >$A/product/journals/$m.log 2>&1 || true; done; bash $H/run.sh clean product; bash $H/timing.sh up; bash $H/timing.sh run; python3 -B $H/scan_assets.py $A/timing || echo scan_assets failed

REC-018:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; P=python@sha256:4c2cf9917bd1cbacc5e9b07320025bdb7cdf2df7b0ceaccb55e9dd7e30987419; docker pull -q $P; docker tag $P 4c2cf9917bd1; export LIVE_PREFIX=nca-bl-rec018 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t14 NCA_BIN=$(cat ~/nca123/rel/CURRENT); H=docs/testing/1.2.2-backlog/helpers/REC-018; bash $H/up.sh "$RECORD_OUT/up.log"; sleep 45; python3 $H/setup.py; python3 $H/run.py "$RECORD_OUT" --cases c1,c2,c3

FT-022:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-bl-ft022 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t4; H=docs/testing/1.2.2-backlog/helpers/FT-022; bash $H/up.sh "$RECORD_OUT/up.log"; python3 $H/setup.py; python3 $H/run.py "$RECORD_OUT" --leader-method follower-first

PYFT-001:

    sudo apparmor_parser -R /etc/apparmor.d/wg || true; export LIVE_PREFIX=nca-bl-pyft001 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t7 NCA_BIN=$(cat ~/nca123/rel/CURRENT) PYTHONDONTWRITEBYTECODE=1; ~/nca123/bin/live prepare; ~/nca123/bin/live enroll; python3 docs/testing/1.2.2-backlog/helpers/PYFT-001/check.py --out "$RECORD_OUT"

## Records of this round run again after the merge

Judged at `b1995a73`, before the fixes were merged, and run again unchanged on the merged product (`203d455a`; the runs built `563ee3b6`, which differs from it under `docs/testing/` only). No control was repeated.

| Record | Run | Result |
|---|---|---|
| COR-092 | [51425780201](https://github.com/nabedra/container-apps/actions/runs/51425780201) | 24 of 24 checks |
| COR-104 | [51425788420](https://github.com/nabedra/container-apps/actions/runs/51425788420) | 424 of 424 expected rows, none extra |
| RES-302, seeds 1 to 20 | [1-4](https://github.com/nabedra/container-apps/actions/runs/51425740479), [5-8](https://github.com/nabedra/container-apps/actions/runs/51425749859), [9-12](https://github.com/nabedra/container-apps/actions/runs/51425757750), [13-16](https://github.com/nabedra/container-apps/actions/runs/51425765574), [17-20](https://github.com/nabedra/container-apps/actions/runs/51425773023) | 215 checks, none failed; 6 events in each of 20 seeds, 40 leader kills |
