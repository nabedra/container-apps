# VBOX-003 · FAIL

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
  kill. The engine unit sets its entire memory limit to guest RAM.
  The daemon then created and booted a new VM from disk.

The one standalone hash in the first log is the driver before the test
trust substitution. The running host SHA-256 was
`5eef7613cee49a92d90239a41dff8687db07841241e0cc676cac1eed8d95c298`.
The guest hash is marked `-`. A registry startup exited before the fixture
started. The next invocation reached the guest and ran the first group once.

One attempt remains. After the fix use `resume` for the failed single
command and all unobserved parts. These include the three activity holds,
default timer, disabled-timer control, forced close, all four bursts,
single SSH, TCP and HTTPS wakes, both sets of 20 timed wakes and the
capacity denial. There is no p95 verdict yet.
