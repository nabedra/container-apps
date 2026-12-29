# VBOX-016 · PARTIAL_PASS

One run on 2026-12-29 at `7d2e0f9420ed6f4fc72beca11af35242b3c86710`.
The controller accepted `sleep_after=1h` and `remove_after=30d`. The
owner excluded automatic sleep, so the one-hour transition remains
unverified. That boundary within 60 seconds is the only outstanding
observation. All sleep transitions in this run were manual.

[Commands and fixture](../../helpers/VBOX-016/README.md) ·
[Transcript and binary hashes](assets/VBOX-016/run.txt)

- After 23 hours, a guest command wrote a marker in each box. The named
  and unnamed boxes recorded `used_at` within 7 and 9 ms respectively,
  visible after 71 and 59 ms. Metadata reads 23 hours later found both
  asleep with those same timestamps.
- The unnamed box was present 4.992 s before its one-day deadline and
  gone 640 ms after it. The named box stayed, woke on day 31 and returned
  the marker. The separate 30-day box was present 4.989 s before expiry
  and gone 2.489 s after it. Both expired disks disappeared.
- With 11,536,013,721 bytes available, one running and one sleeping
  4 GiB box occupied 8 GiB. A third 4 GiB request waited. After cancelling
  it, explicit removal of the running box and then the sleeping box
  deleted both files and reduced allocated space to 4 GiB and then zero.
- With a local S3 receiver, two 4 GiB boxes slept in reverse creation
  order. Both had confirmed copies. A third box ran after only the
  oldest sleeper lost its local disk. Once space was free, waking it
  fetched 104 blocks, recreated the disk and read the original marker.
- **Negative control** — with both deadlines disabled, the named and
  unnamed guests kept the same running processes through day 31.
  The younger guest was 2,678,406,881 ms old at the final check.

One isolated Linux x86_64 WSL2 machine ran the controller and KVM guests
on 12 GiB of XFS with systemd 259 and Docker 29.1.3. Each guest had one
CPU and 1 GiB RAM. Lifetime checks used 2 GiB disks. Only the controller
process received wall-clock offsets. The host clock stayed unchanged.
The running driver with the local release trust root had SHA-256
`990d220618d3b6438d35e452e1ac564380369efd15770a1d6a00d9df768ec184`.
