# VBOX-021 · FAIL

Both engines ran as user **61208** and group **61208**. The two disks
also had the same owner. The record requires distinct non-root users.
The file probes found no cross-box access.

[Selected output and hashes](assets/VBOX-021/run.txt) ·
[Fixture and commands](../../helpers/VBOX-021/README.md)

One run on 2026-12-29 at `7d2e0f9420ed6f4fc72beca11af35242b3c86710`.
One WSL Ubuntu x86_64 KVM host ran two guests with a private controller,
systemd 259, Linux 6.18.58.1 and Docker 29.1.3. The host driver linked
the unmodified daemon library. Its live executable SHA-256 was
`2409cc288b866f67355fea719445d233a09813461690afbfba7009df8a117576`.
The temporary release used the staged runtime from `b27530db2`.

* Each engine had 14 threads. All had active syscall filtering,
  no effective, permitted or bounding capabilities, and no new privileges.
  Their network and mount namespaces differed from each other and the
  controller. Both held the KVM device and their own disk open.
* Both disks and the controller database had mode 0600. Neither engine
  held the peer disk or database open. From each engine root, using its
  user and groups, both forbidden opens returned ENOENT. The same reader
  recovered the guest's own synced disk marker in both controls.
* Both guests had the requested one vCPU, 1 GiB RAM and 2 GiB disk.
  Each service had 100,000 µs CPU per 100,000 µs period, zero swap and
  a 1,115,733,440-byte limit including 41 MiB of host overhead.
  Peak usage was 935,055,360 and 126,201,856 bytes.
* The first guest continuously updated 704 MiB for 60.008 seconds.
  The peer returned its marker in all 60 one-second slots.
* The disposable socket fixture used the host library's activity reader.
  It rejected one truncated reply, one oversized header and one unknown
  operation. Largest individual heap requests were 32, 32 and 256 bytes,
  below the 65,536-byte frame bound. Both engine processes stayed up,
  both guests remained running and both markers matched afterwards.

The missing guarantee is a separate host user for each engine. After
repair, the next observation would compare both live user IDs and disk
owners. No rerun was made.

At `ee860a6f6` the launcher requests a fresh dynamic user and group
per engine and checks the peer's nonzero, matching IDs before device
and disk handoff. A random 104-bit suffix minimizes collisions with
existing account names. The Linux library compiled with
`cargo check --offline --locked --lib -j1`. Existing engines retain
their old IDs until relaunched. Runtime separation remains unverified.
