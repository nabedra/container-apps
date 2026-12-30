# VBOX-017 · PASS

The only failure in the first run was a truncated KVM remedy in
`nca machines`. The final run checked just that refusal on 2026-12-29.
[Commands and fixture](../../helpers/VBOX-017/README.md) ·
[First run and SHA-256 hashes](assets/VBOX-017/attempt-1.txt) ·
[KVM rerun and SHA-256 hashes](assets/VBOX-017/attempt-2.txt)

## First run at `1765534d99d9f28382d0de7fe9151c3d955ad2c3`

WSL Linux 6.18.58.1 x86_64, systemd 259, Docker 29.1.3 and KVM hosted
separate controller and worker processes on a private network. The worker
had a 16 GiB XFS data volume. The integration binaries used the temporary
public key of the VBOX-024 signed release fixture. The CLI hash started
with `12caad08494b`, the daemon driver with `d081c39d4a71`.

| Fixture | Machine fact and CLI remedy |
| --- | --- |
| Simulated aarch64 input to the architecture parser | Both reported arm64 and advised using x86_64 |
| Simulated Linux 6.7.12 release string | Upgrade Linux to 6.8 or later |
| Read-write open of KVM denied by a private mount | API advised enabling nested virtualization and granting access to `/dev/kvm`. The CLI cut the path to `/dev/k…` |
| mkfs.ext4 absent from PATH | Install e2fsprogs for mkfs.ext4 |
| mkfs.xfs absent from PATH | Install xfsprogs for mkfs.xfs |
| New x86_64 worker with all prerequisites | API reported ready and CLI showed yes |

With only the controller missing mkfs.xfs, the request stayed pending
without a machine. The reason advised enabling nested virtualization or
adding a supported Intel type such as m8i.large. After worker enrollment
started, the worker reported ready at 22.778 s and the same request ran
there at 24.487 s, 1.709 s after readiness. The controller allocated nothing.

The 4-core, 4 GiB guest with a 4 GiB disk reserved 1 core, 4 GiB RAM and
4 GiB disk. Available CPU fell from 3.75 to 2.75 cores. Four parallel
shell loops ran through `Vm::exec` on four guest CPUs. The worker and
VM threads used CPUs 8, 10, 12 and 14. The service allowed four cores.
At host load 2.145, its kernel CPU counter rose by 39.670 CPU-seconds
in 10.001 seconds, **3.967 CPU-seconds per second**.

Separate placements left only 3 GiB RAM, 0.75 core or 3 GiB disk free,
with the other resources sufficient. Each stayed pending for lack of
room, with no machine, allocation or guest disk. Deleting each request
and the running guest left the list empty and all allocations at zero.

## KVM only at `87bfea54a79e0dbcdd0a5777c0f6b631ca7bc8e2`

A fresh controller had the same read-write denial. Both the API and
`nca machines` displayed the complete remedy, “enable nested virtualization
and allow access to /dev/kvm”. This used the unchanged build outputs,
CLI `16107e6d7513…` and daemon driver `bbd95db99f1d…`.
