# VPROOF-001 · Start and copy on the laptop

**PASS** · 2026-12-29 · base `9717a5c2d` · proof `731160dbe`

WSL Ubuntu 26.04.1, Linux 6.18.58.1, Ryzen 9 8945HS, 16 logical CPUs,
24,033 MiB, KVM. Initial load 1.34. [Cloud Hypervisor v55.0](https://github.com/cloud-hypervisor/cloud-hypervisor/releases/tag/v55.0)
([Apache-2.0 and BSD-3-Clause](https://github.com/cloud-hypervisor/cloud-hypervisor/tree/v55.0/LICENSES)),
x86-64 static binary SHA-256 `ce7133bf535ed5a4e2a63ea1f26025445a5b1241f73ddfb81ff2fbcb2e803a59`.
[All observations and image hashes](assets/VPROOF-001/results.jsonl) ·
[Engine and guest log](assets/VPROOF-001/run.log).

| Milliseconds, 20 each | First | p95 | Maximum | p95 limit |
| --- | ---: | ---: | ---: | ---: |
| New machine | 553.8 | 528.2 | 553.8 | 1000 |
| Wake, 1 GiB | 2024.7 | 109.6 | 2024.7 | 1000 |
| Parent pause, 1 GiB | 6771.2 | 279.7 | 6771.2 | 1000 |
| Sleep, 1 GiB | 16982.5 | 687.3 | 16982.5 | — |
| Wake, 4 GiB | 242.5 | 90.8 | 242.5 | 1000 |
| Parent pause, 4 GiB | 54659.7 | 489.3 | 54659.7 | — |
| Sleep, 4 GiB | 58339.2 | 884.7 | 58339.2 | — |

The first 1 GiB fork paused the parent for **6.77 s**, even with the snapshot in RAM.
With 4 GiB touched, the first fork and sleep wrote separate 4.5 GiB snapshots to
XFS and took 54.66 s and 58.34 s. [WSL load](assets/VPROOF-001/load.txt)
rose to 25.46 during that cycle, with high disk waits.
The other 19 forks at each size followed a wake. [Copy-on-write restore](https://github.com/cloud-hypervisor/cloud-hypervisor/blob/v55.0/docs/snapshot_restore.md#copy-on-write-restore)
allows XFS to share unchanged memory blocks with the previous snapshot.
Each guest first wrote a distinct number on every 4 KiB page of 1 or 4 GiB,
then changed 1 or 4 MiB before each sleep and fork. This mix does not establish
a one-second bound for repeated forks from newly booted machines or heavy writers.
The engine warned that the host kernel lacked core scheduling for SMT isolation.
This check measures speed and process state only.

- Start ran from the first disk clone through the serial answer to `/bin/uname -sr`
  (`Linux 7.2.8+`), including kernel boot. The last machine then ran systemd 255
  as PID 1 and Docker 29.1.3. A BusyBox container printed `WP0_DOCKER_OK` and exited 0.
  Provisioning a missing image returned 1 and created no disk.
- Each guest had one CPU and 512 MiB above the touched memory. Sleep ran from
  pause through snapshot and engine exit. Wake ran from engine creation through
  the continuing process's answer. Parent pause included snapshot, disk clone,
  resume and that process's answer. Guest sync preceded pause. Each answer
  checked a memory sample, PID and evolving value. A separate sweep checked
  every tagged page after each response. The parent slept before the child ran.
  Parent and child both continued from the saved sequence and changed it differently.
- Writing and syncing 256 MiB on file-backed XFS took 3408.4 ms. Its block-sharing
  clone took 2.5 ms. The two files compared equal.

To repeat, use a short working path on Linux with KVM, Docker, GCC, xfsprogs
and sudo. The [fixture](../../helpers/VPROOF-001/fixture.sh) embeds the same
program originally added to the image with debugfs. Rebuilds can differ in
package revision and filesystem metadata. Use one image for both hosts.

```sh
h=docs/testing/1.3.0-wp0/daemon/helpers/VPROOF-001
gcc -Wall -Wextra -Werror -O2 -static "$h/work.c" -o work
bash "$h/fixture.sh" "$PWD/stage" "$PWD/work"
sudo bash "$h/run.sh" "$PWD/stage" >results.jsonl 2>run.log
python3 "$h/summary.py" results.jsonl
```
