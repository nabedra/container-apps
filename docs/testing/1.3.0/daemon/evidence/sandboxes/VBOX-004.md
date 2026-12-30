# VBOX-004 · five live copies, and the original stands still for 571 ms at p95

On 2026-12-30 every sentence and the control were observed in one run. Each of
20 forks of a sandbox with 1 GiB resident held the original up for 310 to 602
ms, **p95 571 ms**, with a limit of one second. The product is `18ad54a4c`, the
helpers are `4579711dd`. This was attempt 1 of 3 in this round. The status
table holds the verdict.

[Whole output and hashes](assets/VBOX-004/complete.txt) ·
[The 20 forks](assets/VBOX-004/complete-forks.txt) ·
[All gaps from 15 ms](assets/VBOX-004/complete-gaps.txt) ·
[Machine](assets/VBOX-004/complete-machine.txt) ·
[Fixture and command](../../helpers/VBOX-004/README.md)

## Six machines from one

The original had 1 CPU, 2 GiB of RAM and an 8 GiB disk. It ran a busy server
with 1 GiB of random bytes, a counter at 41, and a page in Chromium with a typed
value that was never sent. All six machines ran at the same time.

| Compared | Result in the original and its five copies |
| --- | --- |
| First 32 random bytes, read by the first command each copy got | 6 distinct |
| 20,480 samples of 32 bytes read by such commands | none in two machines |
| 3,508 samples drawn by a program that was running at the copy | none in two machines |
| SSH host key, machine ID, hostname, address | 6 distinct of each |
| Marker and 1 MiB file on the disk | the original's, six times |
| Server: process ID, random name in memory, counter 41, digest of its 1 GiB | the original's, six times |
| Same browser tab, loaded once, with the typed value | the original's, six times |

Then each machine got its own marker and its own counter, 42 to 47. All six
kept their values. `copy-3` was removed, and the other five kept theirs, also
after the 15 further forks. The original kept its page and its 1 GiB and was
never restarted. The first samples of all 21 machines differ, and none of the
81,920 samples appears in two of them.

## The pause

A program in the original sent a packet every 10 ms, and the host's kernel
stamped its arrival. The pause is the longest gap from the fork's call to one
second after its answer. All 20, in order, in milliseconds:

| Forks | Longest gap |
| --- | --- |
| 1 to 5, the live copies | 503.5, 480.2, 550.9, 602.2, 571.1 |
| 6 to 10 | 412.2, 318.7, 322.8, 335.8, 332.0 |
| 11 to 15 | 464.9, 309.9, 335.9, 328.6, 333.1 |
| 16 to 20 | 323.2, 338.6, 541.8, 324.0, 324.5 |

- **p95** is the 19th of 20 in order of size: 571.1 ms. The median is 336 ms.
- **No other long gap.** Of 13,635 packets none was lost. Outside these 20 gaps
  the longest was 32.6 ms, before the first fork.
- **1 GiB resident at every fork.** The server's own size was 1,066 MiB. The
  host held 2,006 to 2,008 MiB of the guest's RAM just before and just after
  each fork, nothing of it swapped out, and the engine saved as much each time.
- **Nothing was killed.** All engines report success, with no out-of-memory
  event. With six guests, 26.3 of the machine's 30.8 GiB were still available.
- A fork answered after 3.8 to 4.5 s. The original ran on during most of that.

## Control

A disposable guest had neither of the two parts that renew random state after a
copy: its kernel did not find the device that announces one, and its agent was
built without that step. The same check rejected both of its copies. They
shared 2,025 and 2,028 of 2,048 samples with their original, and the running
program's first draw was identical. In the last of the five real copies the
kernel's log has "crng reseeded due to virtual machine fork". The heartbeat has its own control:
an engine stopped for 1.5 s showed as a gap of 1,504.7 ms.

## One packet with the old name

Each of the five live copies sent one packet that had its own address but still
the original's hostname. It arrived 0.9 to 1.0 s after the fork's answer. By
its number it was sent 0.1 to 0.2 s before the answer, if the copy kept its pace
of 10 ms, so it probably waited for the first address lookup. That is not
proven. Every hostname read by a command was the copy's own.

## Before this run

- **Rehearsals on older code** the same night, with fewer copies and forks,
  repaired the fixture and found two defects. The second fork killed the
  original, because saving its memory went over its limit. With that repaired
  ([1074](https://github.com/nabedra/container-apps/pull/1074)), each fork
  still held the original up for 3.0 to 3.4 s with 2 GiB of RAM and for 7.6 s
  with 4 GiB. Pull requests
  [1081](https://github.com/nabedra/container-apps/pull/1081) and
  [1089](https://github.com/nabedra/container-apps/pull/1089) shortened that.
  This run had 2 GiB. It did not measure the default size of 4 GiB. A last
  rehearsal on `18ad54a4c`, with one copy and three forks, held as well.
- **2026-12-29:** the controller was not ready within the fixture's 180 s on a
  busy laptop, so nothing was observed. [Output](assets/VBOX-004/run.txt)

## Machine

One EC2 m8i.2xlarge with nested KVM (8 vCPUs, 32 GB), Linux 7.0.0-1021-aws,
systemd 259, Docker 29.1.3, an XFS volume in a file on a 150 GB gp3 disk with
500 MB/s. It built the programs and ran one controller with a temporary release
key. The running engine's SHA-256 was `03463470c2a4…`, the staged one's. The
machine lived 7.6 minutes and cost $0.06. No disk or object was left.
