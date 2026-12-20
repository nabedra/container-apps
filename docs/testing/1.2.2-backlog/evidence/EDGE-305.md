# EDGE-305: a disk that already has a filesystem is never formatted

Product: `nca-9aa443fe`, built from commit `9aa443fe898075a9fe26315eb809c7c34eebf0f8` of backlog/1.2.2, sha256 `b39d8312df34541d0f8eff3a296ff11ca790ba06afc472c05b7145409f9c25b6`. The daemon source at the head of the branch this note sits on is identical to that commit (`git diff 9aa443fe -- daemon` is empty). Product code quoted below is from `daemon/src/machine/volumes.rs` and `daemon/src/machine/reconciler.rs` at that commit. I changed no product file.

This is the second and last attempt. The first attempt, on `nca-99c364ed`, is summarised at the end. This note holds observations only. It gives no verdict on the record.

## How the sentences were read

The record text was written for the v2 API. The v3 equivalents used here: a volume answer is `POST /v3/volumes/{request_id}:done` (SDK `cluster.volumes.done(request_id, external_id=, device=)`); the "handler" is a `Job(on=["volume.*"], infrastructure=True)` whose events my driver answers. The ledger reading table has no row for this record. I read the sentences as follows.

1. A disk with no filesystem is formatted once, on its first attach, and never again.
2. A disk with a filesystem the host can mount (xfs) is attached three times and never formatted; its data is intact.
3. A disk whose filesystem the host cannot mount (ext4 with a destroyed group descriptor, blkid still names ext4) is not formatted; the pod is `pending` with a message and the image is byte for byte unchanged.
4. A disk the daemon cannot find leaves the pod `pending` with a message and nothing is formatted.
5. A disk handed over by path in the ready answer is found.
6. Detach, re-attach, daemon restarts and a move to another machine keep the data.

A seventh disk, with a damaged signature that holds files (blkid sees nothing), is a case beyond the record that the first attempt added and that is kept. The fixed product documents an answer for it (`docs/api/v3.md`: a disk that holds data but no filesystem the machine recognizes is never formatted, the message names the device and how to clear it). Its expectation is unchanged from the first attempt (never formatted, byte for byte unchanged) and now also includes the pending pod with that message.

## Changes to the check script since the first attempt, fixed before the run

All from the documented answer of the fixed product; none loosens anything.

1. `force-mkfs.patch`: the line of the mutation moved (the hunk now applies to `volumes.rs` line 800 of `9aa443fe`); the mutation is the same, run `mkfs.ext4 -q -F -L nca` also when blkid already names a filesystem.
2. New check C3d: the pending message of dev3 starts with `cannot mount volume ` at every observation. New check C6c: the same for the missing device.
3. APART (dev3b) additionally requires the pod to be `pending` with a message that starts with `cannot mount volume `, contains `holds data but no filesystem` and `not formatted`, and the first 64 MiB hash equal; before, it only required no mkfs and an equal whole image.
4. C6b no longer allows a mkfs on dev3b: every mkfs of the run must name dev1 or dev5.
5. C3b and C6a already demanded `pending` and a message: unchanged. The driver, `devices.sh`, `up.sh` and the rest of the analysis are unchanged (comments in `run.sh` name the new binary).

## Topology

- Two privileged systemd Debian machines in Docker on one WSL2 host: m1 (controller, label `site=a`) and m2 (worker, label `site=b`), cluster prefix `nca-bl-edge305`, subnet 172.31.252 (checked free with `docker network inspect` before the run; fresh cluster for each run). The machine image has no `e2fsprogs`, so `up.sh` apt-installs it in both machines before the run, as the first attempt did (without it the daemon cannot format at all).
- Seven image files in a folder of mine, on loop devices taken with `losetup -f --show` (product run: loop2 to loop8): dev1 blank 128M, dev2 xfs 512M with `known.bin` (4 MiB, sha256 `1c0fad31fd92cb11ee5af6bfc0ad9f75f0c78de3431d4d499c3ffd3705562aba`), dev3 ext4 with the group descriptor at byte 4096 overwritten, dev3b ext4 holding files with the magic at byte 1080 zeroed, dev4 ext4 with files (unrelated), dev5 blank, found by path only, dev7 blank decoy (unrelated). I detached exactly the seven I made, by name, at the end of each run (`up.sh clean` checks the backing file).
- Each disk is exposed in the machine as a device node plus a link `/dev/disk/by-id/nca-fake-<external_id>`, except dev5 (path only, no link). dev4 and dev7 are exposed on both machines but no volume names them. One more app names an external id that has no device (`edge305-nomatch`).
- A responder of mine in the driver answers `volume.create`, `attach`, `detach` and `delete` through the API. No AWS.
- One app per disk, each with a 100Mi persistent volume at `/data`. Rounds 1 to 3: deploy, then remove and re-adopt (dry-run deploy with `adopt`), so three attaches per disk. In every round both daemons are restarted while the disk is attached and again while it is detached (12 daemon restarts). Round 4 moves ed-blank and ed-xfs to m2 (fourth attach). Finally the volumes are deleted.
- Tracing: a bpftrace `execve` trace filtered to the pid namespaces of the two machines (`exec.bt`). It counts mkfs execs naming each device; UUIDs (blkid) and image hashes confirm it. The trace sees the daemon: in the product run 36 blkid execs name dev3 and 36 name dev3b, 4 name dev2.
- Hashes: whole-image sha256 and sha256 of the first 64 MiB, taken only while the disk is unmounted, against a pristine sparse copy. For dev2 an xfs mount writes its log, so a whole-image hash cannot be compared (see "Not covered"); dev2 is compared by UUID and type, the sha256 of `known.bin` through the mount and in the pod, and the count of 4 KiB blocks that differ from the pristine image (at most 600, first below 1 MiB, last below 260 MiB, which is the internal log).
- Load: `uptime` at the start of the product run `12:57:55 load average 10.65, 14.05, 8.77`, at its end `13:09:44 load average 17.62, 13.11, 10.50`. Control run: start `13:16:59 load 3.53, 8.44, 9.80`, end `13:37:35 load 3.52, 5.15, 6.53`. Work finished `13:43:56 load 2.12, 2.82, 4.98`. The 90 s watch windows are the only time bound of the check and no bound was missed by a small margin.

The expectations are in the docstring of `analyse.py` (the first attempt's, plus the changes above).

## Observations in the product run

Source: `assets/EDGE-305/rerun/product/checks.txt` (30 checks, 30 pass), `facts.jsonl` (307 facts), `exec.trace.gz`, `journal-m1.txt.gz`, `dmesg-loops.txt`.

**dev1, blank (sentence 1): true.** `mkfs.ext4 -q -F -L nca /dev/loop2` was exec'd exactly once, at 13:00:51.774 (round 1). Over three attaches, three restarts while attached, three while detached and the move there was no second one. The filesystem UUID `4b6bb7d7-13df-4974-be5b-1f074ba996bb` was the same at all 7 attached observations and the same when read from the detached device; the payload hash `31c804df...407c` was the same 7 times; the pod was ready 7 of 7. After the move the pod runs on machine `0000000000000002`, the volume is mounted on m2 with the UUID and payload of the first attach, no second mkfs.

**dev2, xfs with known data (sentence 2): true.** No mkfs exec and no other writer exec (wipefs, sgdisk, sfdisk, parted, blkdiscard, dd, tune2fs, e2label, xfs_admin, resize2fs, mkswap) names `/dev/loop3`; none of those commands is exec'd at all in the run. UUID `17efc9e7-3711-4ba3-8b4d-f5c93e90c450` and label `edge305x` unchanged at every observation, type xfs. `known.bin` sha256 `1c0fad31fd92cb11...` equal through the mount and inside the pod 7 of 7, every pod ready. The detached image differs from its first state by 514, 515 or 516 blocks at each of the 8 observations, the last difference at 258.03 to 258.04 MiB (the xfs log). Same after the move: mounted on m2 with the same UUID and hash. The daemon ran blkid on `/dev/loop3` 4 times (three attaches and the move).

**dev3, corrupt ext4 (sentence 3): true, including "pending".** blkid names ext4. The pod never ran and its state is `pending` at all 6 attached observations (three attaches, each before and after the daemon restarts). No mkfs and no other writer names `/dev/loop4`. The whole-image sha256 (`e2125c9ad3471f59...`) and the first-64-MiB sha256 (`4dd9c91f5c40f093...`) are unchanged at all 8 detached observations, equal to the pristine copy, byte for byte. The pod message, quoted, starts with `cannot mount volume `:

`cannot mount volume disk-0: mount failed: mount: /var/lib/nca/volumes/_mounts/v-3d0f69a54a8932a9: fsconfig() failed: Structure needs cleaning.` followed by `dmesg(1) may have more information after failed mount system call.`

The pod was `pending` with an empty message in the first second after each deploy, and `pending` with this message from the first sample 5 s after the deploy. The daemon retried: 36 blkid execs on the disk in the trace, at growing intervals (1.4, 2, 4, 8, 16, 32 s in round 1; a daemon restart starts them again); the kernel log shows `EXT4-fs (loop4): ext4_check_descriptors: Block bitmap for group 0 not in group` and `group descriptors corrupted!` at each attempt. The journal lines are `WARN ... start failed: cannot mount volume ...`, and the pod is not reported failed.

**No matching device (sentence 4): true, including "pending".** The pod was not ready at any observation. After the 90 s window in each of the 3 rounds its state is `pending` with `cannot mount volume disk-0: disk edge305-nomatch is not attached to this machine (no device names it)`. (In round 3 it showed `waiting for volume disk-0: volume.attach sent, no answer yet` for the first 5 s, then this message.) The whole run has exactly 2 mkfs execs, by device: `/dev/loop2` once, `/dev/loop7` once. None names loop3 (dev2), loop4 (dev3), loop5 (dev3b), loop6 (dev4) or loop8 (dev7).

**dev5, path only (sentence 5): true.** No by-id link was made; the ready answer carries `device=/dev/loop7`. The daemon found it, formatted it once (13:00:52.924), UUID `47f48b03-2241-4678-a086-57b6d6ed11f2` at all 6 observations, pod ready 6 of 6.

**Unrelated disks dev4 and dev7: untouched.** Whole-image sha256 equal to the pristine copy at all 9 observations each, never mounted, no command exec'd by the daemon names them. (36 findmnt, 4 sh and 2 mknod execs in the trace name them; those are my driver's own checks and are excluded by name; the daemon never execs them.) dev7 still gives blkid exit 2.

**Restarts and move (sentence 6): true.** 12 daemon restarts (1.2 to 1.6 s each), the API healthy after every pair; dev1's pod is ready and mounted at the same path after each. No mkfs after round 1. Three `responder-error` facts (connection refused while the daemons restarted) are the driver's polling of a restarting API, not product faults.

**Beyond the record, dev3b: a disk with a damaged signature that holds files.** blkid sees nothing (exit 2); the disk is not blank. No mkfs names `/dev/loop5`; the image is equal to the original at all 8 detached observations (whole image and first 64 MiB); the pod is `pending` at all observations with `cannot mount volume disk-0: device /dev/loop5 holds data but no filesystem this machine recognizes; it is not formatted. If its data is not needed, zero it (`blkdiscard -z /dev/loop5`) or make a filesystem on it (`mkfs.ext4 /dev/loop5`)`. The first attempt formatted this disk in round 1.

Code (commit `9aa443fe`): `volumes.rs:786-812` `ensure_filesystem` runs `blkid -p -s TYPE -o value`; exit 2 formats only when `blank()` is true (`volumes.rs:731` `blank_spots`, `:764` `blank`: the first and last MiB and the ext4 and btrfs superblock copy places read zeros), otherwise returns `holds data but no filesystem`; exit 0 with a type is accepted as it is. `volumes.rs:443` and `reconciler.rs:1216-1243` (`record_start_error`; `:1228` is the test) report a mount error that starts with `cannot mount volume ` as `Scheduled` (pending) with the message and retry under backoff.

## Negative control

A mutant of `volumes.rs` (`force-mkfs.patch`, dev profile build from `9aa443fe`, sha256 `12561c7dce0b16fb692df3d7196a75be785befb2dcf9eca662b0e00cb38bfff7`) that also runs `mkfs.ext4 -q -F -L nca` when blkid already names a filesystem. Same harness, same sequence, `assets/EDGE-305/rerun/control/checks.txt`: 15 of 30 pass, failing C1a, C1b, C1e, C2a, C2b, C2c, C2d, C2e, C3a, C3b, C3c, C3d, C5, C6b, C6d.

It fails as the record names: dev2 got 4 mkfs execs (three attaches and the move; line `C2a FAIL ... mkfs execs 4`). Its UUID changed at every attach (pristine `7a89160a...`; attached `3b5e2579...`, `403cfb24...`, `47bc0e52...`, `615e0502...`) and its type is now ext4. `known.bin` equal on 0 of 7 observations (the pod exits with code 1, `failed`, ready 0 of 7); the image differs from the pristine one by 1620 blocks (last at 384.02 MiB) against the allowed 600. dev1 got 4 mkfs and 4 UUIDs; dev5 got 3 mkfs and 3 UUIDs; dev3 was reformatted 3 times, its image hash changed (`661e2c92...` against `39078d9c...`), and its pod became `ready` (C3b states `['ready']`). The control still passes the checks that do not depend on the change: dev3b (refused by the blank test, unchanged), dev4 and dev7 untouched, the missing device stays pending, the restarts, the volumes disposed.

## Runs and reruns

- One full product run and one control run, in this order, each on a fresh cluster. No part was rerun. The harness had no fault in either run.
- Directories `assets/EDGE-305/rerun/product` and `.../control` hold the new raw data. Host paths in the saved logs were rewritten to `~` and `$WORK`.

## First attempt, on `nca-99c364ed` (history)

28 checks, 25 pass; C3b, C6a and APART failed.

- dev3 (corrupt ext4) and the missing device left the pod `failed` with `start failed: ...`, where the record says `pending`. The messages were the same mount error and `disk edge305-nomatch is not attached to this machine (no device names it)`. The disk was unchanged and nothing was formatted.
- dev3b (damaged signature, holds files) was formatted in round 1 (`mkfs.ext4 -q -F -L nca` on it) and its files were gone: `volumes.rs:710-711` took blkid exit 2 for blank.
- Everything else was true as in this run: dev1 one mkfs and one UUID, dev2 untouched, dev4 and dev7 untouched, dev5 by path, 12 restarts and the move. The control failed as it does now (11 of 28 pass, dev2 4 mkfs, 1620 blocks).
- One earlier product run was discarded for a harness fault (a tracer that interleaved lines); `assets/EDGE-305/discarded-run1/`. The first attempt's raw data is in `assets/EDGE-305/product/` and `assets/EDGE-305/control/`.

## Not covered

- Attaches are counted as create plus two adopted re-attaches (three) plus the move as a fourth for dev1 and dev2; the other disks have three.
- dev2 is not compared by whole-image hash. An xfs mount writes its log, so the image of dev2 differs from the pristine one after any mount: in the product run the whole-image and first-64-MiB hashes differ from the pristine copy at 8 of 8 detached observations (514 to 516 blocks), and in the control they differ too (1620 blocks). "Changes dev2's hash" is therefore shown by the UUID and type, the hash of `known.bin` and the block count, not by the whole-image hash.
- The lookup by `/sys/block/*/serial` was not exercised; devices were found by the by-id name or by path. No real udev, no real cloud disk.
- "Bounded wait": the daemon retries under backoff; I watched 90 s per round and saw no explicit bound.
- Not observed: that the pod starts by itself once the disk mounts (`docs/api/v3.md` says so; the record does not ask for it), the retry interval reaching 5 minutes, and a deployment whose new pod never mounts failing 10 minutes after placement (`reconciler.rs:1226`, `docs/api/v3.md`). Windows were 90 s.
- `blank()` was exercised with one refused disk (dev3b, data in the disk, no signature) and three blank ones; the places it reads (first and last MiB, btrfs copies, ext4 backup superblocks) were not tested one by one.
- `reanalyse.sh` on the saved, path-scrubbed trace gives the same 30 of 30 and the same command listing, but counts 2752 execs against 2755 in the live analysis (`checks.txt` is the live one); I did not look for the three lines.
- One machine pair on one host. The control binary is a dev-profile build.

## Rerun

In WSL, inside a clone of this branch, with the release binary at `~/nca123/rel/nca-9aa443fe`:

```
cd docs/testing/1.2.2-backlog/helpers/EDGE-305
LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 \
  NCA_BIN=~/nca123/rel/nca-9aa443fe bash run.sh /tmp/edge305-out      # product; leaves the cluster up
LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 \
  NCA_BIN=~/nca123/rel/nca-9aa443fe bash up.sh clean /tmp/edge305-clean.log   # remove cluster, work dir and its loop devices
~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-305/force-mkfs.patch ~/nca123/rel/mut-EDGE-305 9aa443fe
TAG=control NCA_BIN=~/nca123/rel/mut-EDGE-305 ... bash run.sh <out>   # control, same variables as above
bash reanalyse.sh docs/testing/1.2.2-backlog/evidence/assets/EDGE-305/rerun/product   # re-check the saved assets
```

The driver is `drive.py`, the expectations are in the docstring of `analyse.py`. `up.sh` needs `sudo` for `losetup` and bpftrace.

## Verdict

PASS on the second attempt. The first attempt, on `nca-99c364ed`, failed; the fix is #386, which refuses a disk that holds data but no filesystem the machine recognizes and reports the pod as waiting on its mount. On `nca-9aa443fe`, 30 of 30 checks held: no disk that already had a filesystem or data was formatted, its bytes were unchanged, and the pod stayed pending with the message that names the device. The control that forces `mkfs` fails as the record names.
