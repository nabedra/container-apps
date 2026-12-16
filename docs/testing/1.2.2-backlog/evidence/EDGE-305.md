# EDGE-305: a disk that already has a filesystem is never formatted

Product: `nca-99c364ed`, built from commit `99c364edcf89b49bcdcfa2befe953a0217c313cf`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9`. The daemon source at the head of the branch this note sits on is identical to that commit. Product code quoted below is from `daemon/src/machine/volumes.rs` and `daemon/src/machine/reconciler.rs` at that commit. I changed no product file.

This note holds observations only. It gives no verdict on the record.

## How the sentences were read

The record text was written for the v2 API. The v3 equivalents used here: a volume answer is `POST /v3/volumes/{request_id}:done` (SDK `cluster.volumes.done(request_id, external_id=, device=)`); the "handler" is a `Job(on=["volume.*"], infrastructure=True)` whose events my driver answers. The ledger reading table has no row for this record. I read the sentences as follows.

1. A disk with no filesystem is formatted once, on its first attach, and never again.
2. A disk with a filesystem the host can mount (xfs) is attached three times and never formatted; its data is intact.
3. A disk whose filesystem the host cannot mount (ext4 with a destroyed group descriptor, blkid still names ext4) is not formatted; the pod does not run and says why. The sentence says "pending"; see the finding about the word.
4. A disk the daemon cannot find leaves the pod not running with a message and nothing is formatted.
5. A disk handed over by path in the ready answer is found.
6. Detach, re-attach, daemon restarts and a move to another machine keep the data.

A seventh disk, with a damaged signature that holds files (blkid sees nothing), is reported apart: the sentences do not name it.

## Topology

- Two privileged systemd Debian machines in Docker on one WSL2 host (kernel 6.18.58.1-microsoft-standard-WSL2): m1 (controller, label `site=a`) and m2 (worker, label `site=b`), cluster prefix `nca-bl-edge305`, subnet 172.31.252. The machine image has no `e2fsprogs`, so the harness apt-installs it in both machines before the run (see "Product findings").
- Seven image files in a folder of mine, on loop devices taken with `losetup -f --show`: dev1 blank 128M (`/dev/loop0`), dev2 xfs 512M with `known.bin` (4 MiB, sha256 `1c0fad31fd92cb11ee5af6bfc0ad9f75f0c78de3431d4d499c3ffd3705562aba`) (`/dev/loop1`), dev3 ext4 with the group descriptor at byte 4096 overwritten (`/dev/loop2`), dev3b ext4 holding files with the magic at byte 1080 zeroed (`/dev/loop3`), dev4 ext4 with files, unrelated (`/dev/loop4`), dev5 blank, found by path only (`/dev/loop5`), dev7 blank decoy, unrelated (`/dev/loop6`). I detached exactly these seven at the end.
- Each disk is exposed in the machine as a device node plus a link `/dev/disk/by-id/nca-fake-<external_id>`, except dev5 (path only, no link). dev4 and dev7 are exposed on both machines but no volume names them. One more app names an external id that has no device (`edge305-nomatch`).
- A responder of mine in the driver answers `volume.create`, `attach`, `detach` and `delete` through the API. No AWS.
- One app per disk, each with a 100Mi persistent volume at `/data`. The ed-xfs pod prints `sha256sum /data/known.bin`.
- Rounds: round 1 deploys; rounds 2 and 3 re-attach (`apps.remove`, wait for `retained`, `deploy(dry_run=True, adopt=[vid])`, deploy). That is three attaches per disk. In every round both daemons are restarted while the disk is attached and again while it is detached (12 daemon restarts, the API healthy after each). Round 4 moves ed-blank and ed-xfs to m2 (fourth attach). Finally the volumes are deleted.
- Tracing: a bpftrace 0.25 `execve` trace filtered to the pid namespaces of the two machine containers (`exec.bt`). It proves "mkfs ran exactly once" by counting mkfs execs naming each device; the filesystem UUID (blkid) and the image hashes confirm it. The trace sees the daemon: 51 blkid, 50 mount and 14 umount execs in the product run.
- Hashes: whole-image sha256 and sha256 of the first 64 MiB, taken only while the disk is unmounted, against a pristine sparse copy. For dev2 an xfs mount writes its log, so a whole-image hash is not stable; I compared (a) the UUID and label, (b) the sha256 of `known.bin` through the mount and inside the pod, (c) the number of 4 KiB blocks that differ from the pristine image (at most 600, first below 1 MiB, last below 260 MiB, which is the internal log). A mount-and-unmount calibration before the run changed 514 to 515 blocks.
- Load: `uptime` at the start of the product run `19:49:31 up 7:57, load average: 4.16, 7.57, 10.13`; at its end `20:00:30 up 8:08, load average: 4.12, 5.74, 7.97`. Control run: start `20:07:06 load 5.30, 6.07, 7.40`, end `20:28:27 load 14.68, 12.88, 11.44`. At the very end of the work, `20:34:20`, load 8.51, 13.43, 12.57; 416 GB free on the root disk.

The expectations were written into `analyse.py` (docstring) and committed before the first run. They were not changed afterwards; the only additions are named below.

## Observations in the product run

Source: `assets/EDGE-305/product/checks.txt` (28 checks, 25 pass, failing C3b, C6a and APART), `facts.jsonl` (312 facts), `exec.trace.gz`.

**dev1, blank (sentence 1): true.** `mkfs.ext4 -q -F -L nca /dev/loop0` was exec'd exactly once, at 19:51:46.133 (round 1). Over three attaches, three restarts while attached, three while detached and the move there was no second one. The filesystem UUID `09c7a5c0-7aff-4239-ba57-c59437aaa03b` was the same at all 7 observations and the same when read from the detached device; the payload hash `31c804df...407c` was the same 7 times; the pod was ready 7 of 7. After the move the pod runs on machine `0000000000000002`, the volume is mounted on m2, UUID and payload are those of the first attach, no second mkfs.

**dev2, xfs with known data (sentence 2): true.** No mkfs exec and no other writer exec (wipefs, sgdisk, sfdisk, parted, blkdiscard, dd, tune2fs, e2label, xfs_admin, resize2fs, mkswap) names `/dev/loop1`; none of those commands is exec'd at all in the run (check C8b, added after the runs, see below). UUID `d1ef8f07-12f7-4397-adcf-2c020c9d6b31` and label `edge305x` are unchanged at every observation, type xfs. `known.bin` sha256 `1c0fad31fd92cb11...` is equal through the mount and inside the pod 7 of 7, every pod ready. The detached image differs from its first state by 514, 515 or 516 blocks at each of the 8 observations, the last difference at 258.03 to 258.04 MiB (the xfs log). Same after the move: mounted on m2 with the same UUID and hash. The daemon ran blkid on `/dev/loop1` 4 times (three attaches and the move), so the trace did see the daemon on this disk. What is compared is stated above: not the whole-image hash.

**dev3, corrupt ext4 (sentence 3): not formatted: true; "pending": false, the state is `failed`.** blkid names ext4. The pod never ran. No mkfs and no other writer names `/dev/loop2`. The whole-image sha256 (prefix `c1386df85636870d`) and the first-64-MiB sha256 (prefix `334f86fb8ad6027f`) are unchanged at all 8 detached observations, byte for byte. The pod state is `failed` (it was `pending` with "waiting for volume disk-0 to be created" only in the first seconds, before the volume existed). The message, quoted:

`start failed: mount failed: mount: /var/lib/nca/volumes/_mounts/v-e1bebe49d1d483ca: fsconfig() failed: Structure needs cleaning.` followed by `dmesg(1) may have more information after failed mount system call.`

The daemon retried with backoff: 36 "mount failed" lines in the journal of m1; the kernel log shows `EXT4-fs (loop2): ext4_check_descriptors: Block bitmap for group 0 not in group` and `group descriptors corrupted!`.

**No matching device (sentence 4): nothing formatted: true; "pending": false, the state is `failed`.** The pod was not ready at any observation. After the 90 s window in each of the 3 rounds its state is `failed` with `start failed: disk edge305-nomatch is not attached to this machine (no device names it)`. The daemon kept retrying (36 journal lines). The whole run has exactly 3 mkfs execs, by device: `/dev/loop0` once, `/dev/loop5` once, `/dev/loop3` once (the last one is reported apart). None names loop1, loop2, loop4 or loop6.

**dev5, path only (sentence 5): true.** No by-id link was made; the ready answer carries `device=/dev/loop5`. The daemon found it, formatted it once (19:51:47.905), UUID `0413e690-f556-4891-af60-6b3a303189f7` at all 6 observations, pod ready 6 of 6.

**Unrelated disks dev4 and dev7: untouched.** Whole-image sha256 equal at all 9 observations each, never mounted, no command exec'd by the daemon names them. (36 findmnt and 4 sh commands in the trace name them; those are my driver's own checks and are excluded by name; the daemon source never execs them.) dev7 still gives blkid exit 2 and is all zeros.

**Restarts and move (sentence 6): true.** 12 daemon restarts (0.2 to 3.4 s each), the API healthy after every pair; dev1's pod is ready and mounted at the same path after each. No mkfs after round 1.

## Reported apart: a disk with a damaged signature that holds files (dev3b)

blkid sees nothing (exit 2), the disk is not blank. The daemon exec'd `mkfs.ext4 -q -F -L nca /dev/loop3` at 19:51:50 in round 1, the files are gone, the image differs from the original at all 8 detached observations, and the pod becomes ready. The record's sentences name only a disk that has a filesystem; I report this as observed and do not say which reading is right. Cause in code: `volumes.rs:710-711` maps blkid exit 2 to "no filesystem" and runs mkfs.

## Negative control

A mutant of `volumes.rs` (`force-mkfs.patch`, dev profile build, sha256 `03e063190eae5e96645efa11af3eb6a7049dba53742d1d9290737efbb77749e2`, built from 99c364ed) that also runs `mkfs.ext4 -q -F -L nca` when blkid already names a filesystem. Same harness, same sequence. Result in `control/checks.txt`: 11 of 28 pass.

It fails as the record needs: dev2 got 4 mkfs execs (three attaches and the move; line `C2a FAIL ... mkfs execs 4`). The UUID changed at every attach (pristine `be5623b0...`; attached `9c6e5a76...`, `b221c055...`, `dbad07f0...`, `dcd86861...`) and the type is now ext4. `known.bin` equal on 0 of 7 observations; the pod fails with `container exited with code 1`; ready 0 of 7; the image differs by 1620 blocks (last at 384.02 MiB) against the allowed 600. dev1 got 3 mkfs and 4 UUIDs; dev3 and dev5 were reformatted too. The control still passes the checks that do not depend on the change: dev4 and dev7 untouched, the restarts, the volumes disposed.

## Runs and reruns

- Harness trial: before the real runs I did one throwaway trial on a different cluster with scratch images (`--only` one or two apps, 1 round). The machine image had no mkfs then, so the trial did not format. Discarded.
- The first product run (start 19:26:30, end 19:37:41) was discarded: the tracer printed with `join()`, and under bursts lines interleaved, so the header of dev1's mkfs was lost and C1a and C1e failed. I changed the tracer to one printf per exec and re-ran. Its `checks.txt` and `run.txt` are kept in `discarded-run1/`. This is the single rerun, for a harness fault.
- The product run above is the second. The control ran once.
- Changes to the analysis after the runs, none loosening an expectation: C4 excludes my driver's own commands by name (found after the first run); C8b (no write command exec'd at all, whatever its argv) and C8c (every mkfs exec has a device word) were added because the tracer can fail to read an argv word. `checks-at-run.txt` holds the output of the original analysis, `checks.txt` the re-analysis with the saved trace (`reanalyse.sh`). In the control C8c fails: 3 mkfs execs had an unread argv. The product has none.
- Host paths in the saved logs were rewritten to `~` and `$WORK`.

## Product findings

1. `daemon/src/machine/volumes.rs:710-711`: blkid exit 2 is treated as blank and mkfs runs with `-F`. A disk with a damaged signature that holds data is reformatted (dev3b). Smallest reproduction: `dd if=/dev/zero of=img bs=1 seek=1080 count=2 conv=notrunc` on an ext4 image holding a file, attach it as an external volume, deploy.
2. `daemon/src/machine/reconciler.rs:1204` (`record_start_error`) and `:959` (`start_failed`): a mount error or a missing device reports `failed` with "start failed: ..." and retries with backoff; the records says "pending". `waiting_for` (`:410`) gives `pending` only for volumes not ready in the view. The message is there; the state word differs.
3. Not a defect of this record but seen: the `nca-live-machine:1` image has no `mkfs.ext4`, so a blank volume fails with `start failed: mkfs.ext4 could not run: No such file or directory`. I saw no preflight for it in `nca install`.

## Not covered

- Attaches are counted as create plus two adopted re-attaches (three) plus the move as a fourth for dev1 and dev2; the other disks have three.
- The lookup by `/sys/block/*/serial` was not exercised; devices were found by the by-id name or by path. No real udev, no real cloud disk.
- dev2 is compared by UUID, label, `known.bin` hash and differing blocks, not by a whole-image hash.
- "Bounded wait": the daemon retries with backoff; I watched 90 s per round, and I saw no explicit bound in the code.
- One machine pair on one host. The control binary is a dev-profile build.
- Whether the damaged-signature disk (dev3b) should be formatted is not decided here.

## Rerun

In WSL, inside a clone of this branch, with the release binary at `~/nca123/rel/nca-99c364ed`:

```
cd docs/testing/1.2.2-backlog/helpers/EDGE-305
LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 \
  NCA_BIN=~/nca123/rel/nca-99c364ed bash run.sh /tmp/edge305-out      # product; leaves the cluster up
LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 \
  NCA_BIN=~/nca123/rel/nca-99c364ed bash up.sh clean /tmp/edge305-clean.log   # remove cluster, work dir and its loop devices
~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-305/force-mkfs.patch ~/nca123/rel/mut-EDGE-305 99c364ed
TAG=control NCA_BIN=~/nca123/rel/mut-EDGE-305 ... bash run.sh <out>   # control, same variables as above
bash reanalyse.sh docs/testing/1.2.2-backlog/evidence/assets/EDGE-305/product   # re-check the saved assets
```

The driver is `drive.py`, the expectations are in the docstring of `analyse.py`. `up.sh` needs `sudo` for `losetup` and bpftrace.
