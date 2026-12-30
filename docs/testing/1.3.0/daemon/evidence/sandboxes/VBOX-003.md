# VBOX-003

On 2026-12-30 every sentence and the control were observed in one run on one
build. The default and the 30 s timers put idle sandboxes to sleep on time, both
HTTPS groups woke the same server, and p95 of a wake was 453 ms with 1 GiB
resident and 461 ms with 4 GiB.

[Output and hashes](assets/VBOX-003/whole.txt) ·
[Machine](assets/VBOX-003/whole-machine.txt) ·
[Every engine](assets/VBOX-003/whole-engines.txt) ·
[Commands and fixture](../../helpers/VBOX-003/README.md)

The product is `b21858253`, the helpers are `139981973`. One EC2 m8i.2xlarge
with nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker
29.1.3) built the programs and ran one controller, the production ingress and
guests of 1 CPU on XFS. The check took 11.4 minutes and cost $0.11 with the
build. Nothing was left.

## Falling asleep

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

## Waking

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
other box was saved meanwhile. Each timed wake came about 15 ms after its sleep, so
the saved memory was probably still in the machine's page cache. A wake that has
to read it from the disk was not timed.

With another box taking all available memory, one wake returned HTTP 503 after
59.5 s: `starved waits: waiting for space on a ready machine holding the source
disk`.

## Engines

All 67 engines ended cleanly. None was killed and none reached its hard memory
limit. The kernel slowed them 7,268 times at the lower limit. The first save with 4 GiB resident took 11.7 s, the next nineteen 0.2 s.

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
