# VBOX-003

On 2026-12-30 every sentence and the control were observed in one run at
`b21858253`. The sentences about memory after a wake ran again on the release
commit `18ad54a4c`: 41 of 41 wakes brought the programs back, and p95 was 445 ms
with 1 GiB resident and 447 ms with 4 GiB.

**Limit:** these times hold while the host still has the saved memory in its page
cache. A wake that reads it from the disk took 1.1 to 1.7 s.

## The wakes on the release commit

[Output and hashes](assets/VBOX-003/repeat.txt) ·
[Machine and runtime](assets/VBOX-003/repeat-machine.txt) ·
[Every engine](assets/VBOX-003/repeat-engines.txt)

The product is `18ad54a4c` with the release's final runtime (engine `03463470c2a4`,
tools `40f65d51b39f`), the helpers are `8a4aa5908`. The machine and the guests are
the same as below. It cost $0.04 and nothing was left.

| Use | Matches | Median | p95 (19th of 20) | Slowest |
| --- | ---: | ---: | ---: | ---: |
| Command, 1 GiB resident | 20 of 20 | 430 ms | 445 ms | 445 ms |
| Command, 4 GiB resident | 20 of 20 | 434 ms | 447 ms | 452 ms |
| 50 commands at once, 1 GiB | 50 of 50 | | | 5,328 ms |

Each of these had one wake, one start, the same marker and the same boot ID.
`restarted_at` stayed unset. This version starts a sandbox from its disk in the same
call when its memory can't come back. That is no wake here, so the check counts such
starts and fails them: 0 of 51 in this run. A forced sleep closed its open connection.

All 58 engines ended cleanly, none was killed and none reached its hard memory limit.
A save leaves out memory that was never used: 1,162 of 2,048 MiB and 4,376 of 5,120 MiB
were written. The first save with 4 GiB resident took 8.1 s, the next nineteen 0.2 s.

Not repeated: the timers and holds, the control, metadata reads, the reservation, single
wakes and bursts through SSH, TCP and HTTPS, and the capacity answer. Between the two
commits the idle clock changed only in one error text. The code that waits for a wake
got one more case, for a wake that failed.

## Limit: a wake from the disk

Five more wakes at each size, not judged, came after the host's page cache was emptied.
All ten kept the marker and the boot ID.

| Resident | Median | Range | Read from the disk |
| --- | ---: | ---: | ---: |
| 1 GiB | 1,420 ms | 1,110 to 1,501 ms | 134 to 147 MiB |
| 4 GiB | 1,575 ms | 1,339 to 1,655 ms | 179 to 188 MiB |

The 40 timed wakes above read 0 MiB. The volume is a file mounted through a loop
device, as the product does it where the data directory is not on XFS with reflink,
and the host had 7.4 GiB of that file in memory. The saved memory file itself had 0 MiB
in the cache, also right after a sleep. So a sandbox whose pages the host has dropped
wakes at the slower times. By the code, one on a data directory that is already XFS
always does, but that layout was not run. The disk delivers up to 500 MB/s and 6,000
operations a second. A rehearsal with the previous engine gave medians of 1,539 and
1,701 ms.

## The whole record

[Output and hashes](assets/VBOX-003/whole.txt) ·
[Machine](assets/VBOX-003/whole-machine.txt) ·
[Every engine](assets/VBOX-003/whole-engines.txt) ·
[Commands and fixture](../../helpers/VBOX-003/README.md)

The product is `b21858253`, the helpers are `139981973`. One EC2 m8i.2xlarge
with nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3) built the programs and ran one controller, the production ingress and
guests of 1 CPU on XFS. The check took 11.4 minutes and cost $0.11 with the
build. Nothing was left.

### Falling asleep

| Sandbox | Held | Then |
| --- | ---: | --- |
| Default setting, no use | | Asleep after 603.0 s, by the committed events |
| 30 s, foreground command | 60.0 s, running | Asleep 34.6 s after release |
| 30 s, open connection | 60.0 s, running | Asleep 34.6 s after release |
| 30 s, 10% CPU loop | 60.1 s, running | Asleep 36.6 s after release |
| **Control**, `sleep_after=None` | | Running after 660.0 s, no sleep event |

The loop used 6.0 CPU seconds in 60.0 s. All four automatic sleeps left a
reservation of 0 CPU and 0 memory. A forced sleep closed the open connection.
After another sleep, three reads and three lists all said `asleep`, and the
record, its wake count and its reservation of zero did not change.

### Waking

The server held 1 GiB in memory. Each group had a new sleeping box, one wake,
one start, the same marker and the same boot ID in every answer.

| Use | Single | 50 at once | Slowest of the 50 |
| --- | ---: | ---: | ---: |
| Command | 458 ms | 50 of 50 | 5,550 ms |
| SSH | 628 ms | 50 of 50 | 4,254 ms |
| Forwarded TCP | 307 ms | 50 of 50 | 602 ms |
| HTTPS | 304 ms | 50 of 50 | 605 ms |

| Resident | Matches | Median | p95 (19th of 20) | Slowest |
| --- | ---: | ---: | ---: | ---: |
| 1 GiB | 20 of 20 | 444 ms | 453 ms | 458 ms |
| 4 GiB | 20 of 20 | 448 ms | 461 ms | 467 ms |

A time runs from the SDK call to the complete answer. Load was at most 1.8 and no
other box was saved meanwhile. Each timed wake came about 15 ms after its sleep, with
the volume in the page cache as measured in the later run.

With another box taking all available memory, one wake returned HTTP 503 after
59.5 s: `starved waits: waiting for space on a ready machine holding the source
disk`.

### Engines

All 67 engines ended cleanly. None was killed and none reached its hard memory
limit. The kernel slowed them 7,268 times at the lower limit. The first save with
4 GiB resident took 11.7 s, the next nineteen 0.2 s.

## Earlier attempts

The fixture was rehearsed twice on 2026-12-30 with fewer wakes, before the memory
limits of #1074. In both the kernel killed the engine at its first sleep with 4 GiB
resident.

On 2026-12-29 two attempts ran on WSL. At `b27530db2` the default and the 30 s
timers missed their deadlines, p95 was 945 ms at 1 GiB and 1,091 ms at 4 GiB, and
both HTTPS groups timed out before any sleep, because the fixture's certificate
authority had no key usage. Command, SSH and TCP kept the server.
[Observations](assets/VBOX-003/resume.txt). The missed deadlines were never
reproduced on EC2, so what caused them on that laptop is not proven. At
`bfbd27bd9` the first wake lost the server: the kernel killed the engine for
memory and the machine booted a new guest from disk.
[First group](assets/VBOX-003/first.txt) ·
[System and kernel events](assets/VBOX-003/journal.txt)
