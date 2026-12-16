# COR-315 expectations, fixed before the run

Product: `nca 1.2.2` at `99c364ed`, binary `~/nca123/rel/nca-99c364ed`. Everything below is written before the first run of `check.py`; the check does not change an expectation after a failure.

## Names (reading table plus the gaps it does not cover)

| The record says | Read as | Source |
|---|---|---|
| external backing, persistent volume with a volume handler | `Volume(type="persistent")`; the handler is a job subscribed to `volume.*` with `infrastructure=True` (deployed), and the script of this check answers with an infrastructure key | README table, COR-089 |
| volume local to a machine | `Volume(type="local")` | README table |
| `volumes.resized` (answer, v2 `POST /v2/volumes/{id}:resized`, body `{}`) | `volumes.done(request_id)`, `POST /v3/volumes/{request_id}:done` with `{}`, infrastructure key; the request id is in the `volume.resize` event data and in `VolumeStatus.request_id` while the state is `resizing` | v3.md, `_volumes.py` |
| `volumes.get(app_id, name)` | `volumes.get(volume_id)`, the id found with `volumes.list(app_id=...)`; the size is `size_bytes` | EDGE-024 note |
| the `volume.resize` event "with `external_id` and the new size" | `data.external_id`, `data.size` (size string, "2Gi"), also `volume_id`, `app_id`, `name`, `slot`, `request_id` | `volumes_v2.rs` `event_data` |
| "the disk allocated on VM2 in `nca machine get`" | `resources.allocated.disk` of `nca --json machines`, for the machine the slot runs on ("VM2" is that machine, not necessarily `m2`) | EDGE-024 check |
| "same generation" | `Pod.generation` of `apps.pods(app_id)` | status.py |
| "3 Docker machines" | the fixture's 4 machines | RULES.md |
| EDGE-024 growth check | a growth must fit the machine's free disk; here it always does (sparse files, hundreds of GB free) | EDGE-024 note |

Not in the table, so not changed: no number, size, bound or duration of the record is changed. Where the record gives a figure for 2Gi only ("at least 1.9 GiB"), the 3Gi step uses the same ratio, 0.95 of the declared size (2.85 GiB). That ratio is mine and is named as such in the note.

## What is built

Per machine, `e2fsprogs` is installed if `mkfs.ext4`, `resize2fs`, `blkid` or `debugfs` is missing (the machine image lacks them; the daemon needs `mkfs.ext4`, `blkid` and `resize2fs` for a persistent disk). The backing is a sparse file `/var/lib/nca/cor315-<volume_id>.img` in the machine container (its disk is the WSL disk), attached with `losetup --find --show`; the exact device names the script got are the only ones it ever touches (`losetup -c`, `losetup -d`). The file is created blank (`truncate -s 1G`): the daemon makes the ext4 file system at the first mount.

Handler (script): `volume.create` and `volume.attach`: create the image, attach, answer `external_id=cor315-<id>, device=<loop>`. `volume.resize`: `truncate -s <size>`, `losetup -c <loop>`, then `volumes.done(request_id)`. `volume.detach`: `losetup -d`, answer. `volume.delete`: remove the image, answer. A hold flag keeps the resize answer back (hold 1: before touching the backing; hold 2: after `truncate` and `losetup -c`, before the answer).

Pod (external app `cor315-ext`, `scale=1`, `port=None`, busybox): a writer loop appends `<n> <uptime centiseconds>` to `/data/w/stream` every 50 ms; a failed write is appended with its message to `/tmp/werr` of the container. Files `f1`, `f2` are written with `docker exec` from `seq` (deterministic bytes, the expected sha256 is computed in Python): external `f1` and `f2` are 52,428,800 bytes each; local `f1` is 104,857,600 bytes and `f2` 52,428,800.

Observers of a file: in the pod (`sha256sum` through `docker exec`), on the machine at the mount path (`/var/lib/nca/volumes/_mounts/<volume_id>/` for external; the bind-mount source for local), and for external also on the device (`sync`, then `debugfs -c -R "cat /f1" <loop>`, read-only, no page cache of the mounted fs).

## Expectations

External backing, one app, volume `1Gi` -> `2Gi` -> `3Gi`:

- X1 Before any growth: `volumes.get` state `available`, `size_bytes` 1,073,741,824, backing `external`, `external_id` set.
- X2 Redeploy of the same declaration at 1Gi, at 2Gi (after growth 1) and at 3Gi (after growth 2): zero `volume.*` events in the 15 s after each deploy, `volumes.get` unchanged, same container.
- X3 Growth 1 (deploy with `size="2Gi"`): exactly one `volume.resize` event for the volume between the deploy and the end of the step (15 s after the file system showed 2Gi); `data.size == "2Gi"`; `data.external_id` equals the volume's `external_id`; one `request_id`.
- X4 Hold 1 (answer held 25 s, backing untouched), samples at 0, 5, 10, 15, 20 s: `volumes.get.size_bytes` == 1,073,741,824 and state `resizing`; pod `df` total equal to its value before the deploy; the event count stays 1.
- X5 After `volumes.done` returns: the pod's `df -P -k /data` total is at least 1.9 GiB (2,040,109,465 bytes) within 60 s; `volumes.get.size_bytes` == 2,147,483,648 and state `available`.
- X6 Container id (full), `StartedAt`, `RestartCount` (0) and `Pod.generation` of the pod equal before the deploy, after growth 1 and after growth 2; the pod is `ready` at every sample; one container for the app on the machines.
- X7 `f1` (written before growth 1) has its expected sha256 in the pod, on the machine and on the device before growth 1, after growth 1 and after growth 2; `f2` (written between the growths) likewise after growth 2 and in the third observer too.
- X8 Writer: the numbers of `stream` are 1..N with no missing, repeated or out-of-order number; no two consecutive records more than 100 centiseconds apart (a stall of more than 1 s) over the whole run, and the same inside each window from the deploy of a growth to 5 s after the file system showed the new size; `/tmp/werr` is empty; `docker logs` of the container are empty; the writer shell keeps its PID (read from `/proc` at start and end).
- X9 Growth 2 (`size="3Gi"`) with the backing grown first (`blockdev --getsize64` of the loop device equals 3Gi during the hold) and the answer held 25 s: during the hold the pod `df` total is unchanged from its value at the end of step 1 (the file system is not grown before the answer), `volumes.get` is 2Gi and `resizing`; after the answer the `df` total is at least 2.85 GiB (3,060,164,198 bytes) within 60 s; exactly one `volume.resize` event with `size "3Gi"`; X6, X7 and X8 hold.

Local backing, one app, volume `1Gi` -> `2Gi` -> `3Gi` (no handler involved), slot on machine `M`:

- L1 `f1` of 104,857,600 bytes in the pod: sha256 equal in the pod and in the machine's bind-mount source.
- L2 Deploy with `size="2Gi"`: `volumes.get(id).size_bytes` is 2,147,483,648 within 5.0 s of the start of the deploy call (polled every 0.2 s); the sha256 of `f1`, container id, `StartedAt`, `Pod.generation` unchanged; `allocated.disk` of `M` grows by exactly 1,073,741,824 bytes.
- L3 Write `f2` (52,428,800 bytes), deploy with `size="3Gi"`: `size_bytes` 3,221,225,472 within 5.0 s; `f1` and `f2` keep their sha256 (pod and machine); container id and generation unchanged; `allocated.disk` of `M` grows by exactly 1,073,741,824 more, 2,147,483,648 over the baseline.
- L4 Redeploy of the same declaration at 3Gi: `allocated.disk` unchanged, and no `volume.*` event (my reading: the record puts the event under external backing only; no `volume.*` event is expected for the local app in any step).

Negative control: `mutant.patch` replaces `resize2fs <dev>` in `grow_if_needed` (`daemon/src/machine/volumes.rs`) by `umount <mount> && mkfs.ext4 <dev> && mount <dev> <mount>`: the file system is made again on a resize. The same `check.py` on a fresh cluster must fail the hash check X7 after growth 1 (at least the machine and device observers must not give the sha256 of `f1`). Other checks (df, stream, container) may fail too; only X7 is named as the one the record requires.

Rules of the run: load average (`uptime`) at start and end; C: free space read before and during the run, the check stops if it falls below 41 GB; one full run and one control run; a failed part is rerun once and only for a fault of the harness.
