# VBOX-016

On 2026-12-30 every sentence and the control were observed in one run on one
build. The missing one is there too: a sandbox with `sleep_after=1h` slept 2.9 s
after its hour, and was removed 1.0 s after its 30 days.

[Output and hashes](assets/VBOX-016/hour.txt) ·
[Machine](assets/VBOX-016/hour-machine.txt) ·
[Committed events](assets/VBOX-016/hour-events.txt) ·
[Commands and fixture](../../helpers/VBOX-016/README.md)

The product is `b21858253`, the helpers are `139981973`. One EC2 m8i.xlarge with
nested KVM (Ubuntu 26.04, Linux 7.0.0-1021-aws, systemd 259, Docker 29.1.3) built
the programs and ran one controller and guests of 1 CPU and 1 GiB RAM on 12 GiB
of XFS. It took 64 minutes and cost $0.29. Nothing was left.

## Which clock covers what

The record says: "Use a controlled clock." The product says, in
`daemon/src/machine/sandboxes/activity.rs`: "The idle clock is monotonic and
includes open relay sessions." So a shifted wall clock moves the deadlines in days
but not the idle time, on purpose. The reading used here: the controlled clock
covers the deadlines in days, and one real hour covers `sleep_after=1h`. That hour
passed before the first shift, on the box that later expired after 30 days. Only
the controller process got the shifted clock.

## Deadlines

| Deadline | Before it | After it |
| --- | --- | --- |
| `sleep_after=1h`, real time | Running 5.0 s before | Asleep after 2.9 s, by the committed event |
| Unnamed box, 24 h after its last use | Present 5.0 s before | Removed after 0.4 s, its disk too. The named and the 30-day box stayed |
| `remove_after=30d` on the box that slept by itself | Present 5.0 s before | Removed after 1.0 s, its disk too |

- **Uses:** after 23 h one command wrote a marker in the named and in the unnamed
  box. `used_at` was 4 ms after the start of each command and visible within 28 ms.
  The last use before the real hour was recorded to the same millisecond.
- **Reads:** 23 h after that both boxes were asleep, and after a metadata read
  `used_at` was still 23 h old.
- **Day 31:** the named box was asleep, woke and returned its marker.
- **Control:** with both deadlines disabled, a named and an unnamed box kept the
  same running engines through the real hour and day 31. The younger one was
  2,682,000,162 ms old at the last check, and 31 days are 2,678,400,000 ms.

## Disks

- **Removal:** with 9,388,530,073 bytes available, one running and one sleeping box
  of 4 GiB were charged 8 GiB, and a third 4 GiB request waited. Removing the
  running box and then the sleeping one deleted each disk file and gave back 4 GiB
  each time.
- **Pressure with a store:** two 4 GiB boxes slept in reverse creation order and had
  confirmed copies. A third box ran after only the oldest sleeper lost its local
  disk. Its next use fetched 104 blocks, made the disk again and read its marker.

All 13 engines ended cleanly, none was killed and none reached its hard memory
limit. The S3 receiver, the registry and the release are local fixtures.

## Earlier attempt and rehearsals

On 2026-12-29 one run at `7d2e0f942` on WSL showed all but the automatic sleep,
which the owner had left out. [Transcript](assets/VBOX-016/run.txt). That fixture
hid the engines' control groups from the daemon, which by its code never lets a
sandbox sleep when it can't read them. Three rehearsals on 2026-12-30 used minutes in place of the hour. The
first stopped because a box with a stored copy was still there when the store was
removed (HTTP 409), and the order of the cases was changed.
