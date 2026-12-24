# VAWS-003: what counts

Real AWS. One controller (the test machine) and two `t3.medium` workers that `aws.Machines` starts in the
controller's subnet. `aws.Volumes(efs=..., tags=...)`. Apps are pinned to a worker with a machine label and
`requires`. Every app serves its own volumes on plain HTTP through the controller's ingress and writes only
when asked, so a file that is there after a move was not written again. EC2 is asked about every disk; what
NCA says is only used to learn a disk's ID.

A sentence is `PASS` when every part held, `FAIL` when one did not (a limit that passed counts), else
`NOT OBSERVED`, which is also the result of a step that could not start. `aws.sh` exits 0 only if the nine sentences and the control are all `PASS`.

| # | Pass criteria | Observed by | Counts as true | Limit, and the product's interval |
|---|---|---|---|---|
| 1 | Three apps with a persistent volume each run on one machine at the same time: three disks, `gp3`, encrypted, with the owner's tags | Only one worker has the label. One `describe-volumes` call for the three disks | All three pods ready on that worker; three different disks, each attached to it in that one answer; `gp3`, `Encrypted`; each disk has every tag given in `tags=` (the account's three and `team`) | 10 min. Machines and volumes react to events in seconds |
| 2 | An app writes a file with a known checksum, its machine is drained, and it runs on the other machine with the same file; the old machine no longer has the disk | 64 MiB written by the pod, its SHA-256 kept. `drain`. The pod reads the file again. EC2: the disk's attachments and the old instance's devices | Ready on the other worker; same SHA-256; the disk attached to the new instance only and not among the old one's devices | 10 min: the drain's own limit |
| 3 | The same when the machine is ended in EC2 without a drain | The drained worker is removed and ended, a new one joins. `terminate-instances` on the worker that has the apps | The app is ready on the new worker with both files; the disk is attached to the new instance only; the ended one is shutting down or terminated | 12 min: unreachable after 60 s, `volume_force_detach` 5 min |
| 4 | A volume grown from 2 to 4 GiB shows 4 GiB inside the pod without losing the file | The same app deployed with `size="4Gi"`; `statvfs` in the pod | More than 3.6 and at most 4 GiB (ext4 keeps some), the file's SHA-256 unchanged, EC2 size 4 on the same disk | 15 min. AWS grows a disk in minutes; the machine retries at most every 5 min |
| 5 | A deleted volume is gone in EC2 | (a) app removed, volume retained, then `volumes.remove`. (b) app with `retain=False` removed | (a) the disk is there while retained and `InvalidVolume.NotFound` after. (b) `InvalidVolume.NotFound` | 10 min |
| 6 | A shared volume with `efs=`: two pods on two machines write and read each other's files, from the first deploy on, on a file system without any folder of ours | The file system is mounted before and listed, by the kernel alone: the check installs no NFS program. Then the first deploy of a shared app with two 1.2-CPU replicas, one per worker; each writes a file when it starts, a third is written later | Nothing of this cluster in the listing before; two ready pods on two workers without any step by hand; each pod reads the other's files with the SHA-256 the writer computed, and both read the later one | 10 min to ready. A failed mount is tried again at most every 5 min |
| 7 | Without `efs=` the shared volume says that no file system is configured | `aws.Volumes()` without `efs=`, a new shared app, the volume's `message` | The message says that no file system is configured, or names `efs=` | 5 min |
| 8 | A disk type or key that AWS refuses is told on the volume | `type="io2"` (the account may not: AWS answers as for a type it refuses), then `kms_key="alias/nca-vaws-no-such-key"`; the volume's `message` | For each: a message that names the type or the refusal, or the key; the app not ready; no new disk in EC2 a minute later | 10 min. AWS accepts a disk with a wrong key and drops it seconds later |
| 9 | 13 disks attached to one machine all work, on an instance type whose limit allows them | One app with 13 persistent volumes. EC2: the instance's devices. 4 MiB written and read on each | The 13 disks are among one instance's devices; 13 ext4 devices, each gives back what was written. `t3.medium` allows 27 disks beside its system disk | 15 min |
| Control | Negative control: the handler of 1.2.5 fails (1) | The handler and SDK of `30f96d2e9` (release/1.2.5), built here, on a worker without a disk, three apps | Fewer than 3 apps ready and fewer than 3 disks after 5 minutes, one disk did attach, and the reason names `/dev/sdf` or "already in use" | 5 min, after (1) on the product took a fraction of it |

## Readings

- **The control** is changed by [control-tags.patch](control-tags.patch) (the account's tags), a region in its
  environment and a metadata service that answers two hops away (`# hops: 2`), as [READINGS.md](../../../READINGS.md)
  says. While the product runs, a firewall rule on the controller drops the containers' way to the metadata
  service, so the product has AWS's usual one hop. The rule goes before the control.
- **(8) "a disk type that AWS refuses".** The test account allows `gp3` only. AWS answers a type outside that
  with `UnauthorizedOperation`, which is a refusal by AWS like any other.
- **(9)** One app with 13 volumes is on one machine by definition, and its 13 disks are asked for at once, which
  is harder than one after another.

## What could make it wrong

- FAIL without a defect: AWS takes longer than usual to attach or grow a disk; no `t3.medium` in the zone; a
  pull from `public.ecr.aws` fails; another check writes to the file system at the same time (only sentence 6).
- PASS with a defect: the check's workers come from `aws.Machines`, so a shared volume that needs a program only
  this helper installs on a machine (the NFS client) would not show on machines started otherwise.

## Run

```sh
scripts/aws/check run VAWS-003
```

About 75 minutes, one controller, at most 4 `t3.medium` workers (usually 2), about 20 disks of 1 to 4 GiB.
