# VBOX-003 · FAIL

The restored server survived every measured wake. The 4 GiB group missed
the one-second p95 limit. Neither the default nor the 30 s idle timer
put a sandbox to sleep by its deadline.

## Final attempt on 2026-12-29

[Raw observations and hashes](assets/VBOX-003/resume.txt) ·
[Fixture and commands](../../helpers/VBOX-003/README.md)

At `b27530db2a0130605189015a0d8b33f5cb67a6ba`, run the helper with
`resume` in a fresh clone. This repeated only the failed single command
and ran the outstanding cases. One WSL x86_64 KVM host ran a private
controller and one-vCPU guests on XFS. The signed bundle included the
rebuilt engine and its updated NOTICE. Running host SHA-256 was
`89c9157c313cddd9484a0f0b3a813fa4aa4f1b33d696011f4342dcedd6ee3cfa`.
The engine hash starts with `4b7d161b` and the unchanged guest with
`33622efa`. Peak load at sample start was 6.36.

The default 10 minute sandbox remained running through 660 s idle,
outside the required 600–660 s window. The `sleep_after=None` control
also stayed running through 660 s, as required. Neither had a sleep event.
The zero in `default-events` means the last event was still the original
running event.

| 30 s setting | Held awake | 90 s after release |
| --- | ---: | --- |
| Foreground command | 60.070 s | Running |
| Open connection | 60.060 s | Running |
| CPU loop | 60.449 s | Running |

None slept during the hold or by the deadline. Each still reserved
250 millicores and 1 GiB. The loop used 6.001 CPU seconds in 60.002 s.
Forced sleep closed a separate live TCP connection.

| 1 GiB resident | Single match | Burst matches | Slowest in burst |
| --- | ---: | ---: | ---: |
| Command | 1/1 | 50/50 | 17,896.842 ms |
| SSH | 1/1 | 50/50 | 8,096.198 ms |
| Forwarded TCP | 1/1 | 50/50 | 1,303.537 ms |

Each group woke once and kept its marker and boot ID. The first command
used copy-on-write restore followed by resume on the same CPU. Its traced
1,317.773 ms is outside the timing sets. Both HTTPS groups timed out
waiting for a verified TLS connection before sleep. Neither exercised wake.

| Resident | Matches | p95 (19th of 20) | Maximum |
| --- | ---: | ---: | ---: |
| 1 GiB | 20/20 | 945.083 ms | 2,084.875 ms |
| 4 GiB | 20/20 | 1,090.739 ms | 1,200.957 ms |

Each timed SDK command woke once with the same boot ID and marker.
With a 7 GiB occupant leaving zero available bytes, one wake returned
HTTP 503 in 59.511 s and identified the lack of space on the machine
holding the source disk.

Both attempts are spent. A future check needs working HTTPS readiness
for one request and a burst of 50, plus investigation of idle detection
and 4 GiB wake latency.

## First attempt

The first command wake lost the server. On 2026-12-29, one KVM guest
ran on the same WSL x86_64 host throughout, at product commit
`bfbd27bd946da2a6fed54c4026d3dff31c9246dd`. The guest had one CPU,
2 GiB RAM and a 2 GiB disk. Its Python server held 1 GiB in memory
and reported 1,066,216 KiB resident. The checkpoint matched the host CPU.
Load was 2.94 before the wake.

[First group and hashes](assets/VBOX-003/first.txt) ·
[System and kernel events](assets/VBOX-003/journal.txt) ·
[Commands and fixture](../../helpers/VBOX-003/README.md)

- Sleep reduced the reservation from 250 millicores and 2,147,483,648 bytes
  to zero for both. All three metadata reads and three lists reported
  asleep. The wake counter stayed at zero.
- One command produced one waking, one starting and one running event.
  The boot ID changed from `f6d7ea3d…` to `93a3e41b…`. The command exited
  1 with a refused connection and returned no marker. Both `used_at`
  and the previously empty `restarted_at` became 1798578484731.
  Its traced 8,041.614 ms is a diagnostic duration outside the p95 samples.
- The engine rejected the on-demand restore with HTTP 500 while creating
  userfaultfd, reporting “Operation not permitted”. The copy-on-write
  restore then lost the engine to the kernel out-of-memory killer.
  The journal reported 2,084,972 KiB anonymous resident memory at the
  kill. That engine unit set its entire memory limit to guest RAM.
  The daemon then created and booted a new VM from disk.

The one standalone hash in the first log is the driver before the test
trust substitution. The running host SHA-256 was
`5eef7613cee49a92d90239a41dff8687db07841241e0cc676cac1eed8d95c298`.
The guest hash is marked `-`. A registry startup exited before the fixture
started. The next invocation reached the guest and ran the first group once.
