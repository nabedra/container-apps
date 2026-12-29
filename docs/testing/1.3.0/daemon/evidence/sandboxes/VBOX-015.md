# VBOX-015 · PASS

On 2026-12-29 one live resize passed on the first attempt at
`15ab9977b1c80ebf5ca58bbbf2e9e65c8c64fec8`. A fresh controller and
one Cloud Hypervisor guest ran on a WSL x86_64 KVM host with Linux
6.18.58.1, systemd 259, Docker 29.1.3 and a private 80 GiB XFS volume.
One-minute load was 6.59.

[Run commands and fixture](../../helpers/VBOX-015/README.md) ·
[All 60 replies, measurements and binary hashes](assets/VBOX-015/run.txt)

- The API started at 2 CPUs, 4 GiB RAM and 20 GiB disk. At 0.797 s
  a fresh API read showed 4 CPUs, 8 GiB and 40 GiB. At 1.054 s the
  guest reported CPUs 0–3 online, 8,216,116 KiB visible RAM and a
  42,949,672,960-byte disk.
- By 2.053 s the service had reserved 21,474,848,768 bytes of filesystem
  blocks, written and synced 4 KiB at offset 21,474,840,576 and read it
  back intact. The limit was 60 s.
- The service accepted one TCP connection before the resize and closed
  its listener. All 60 numbered requests sent one second apart received
  replies on that connection, the slowest in about 9.8 ms. The boot ID,
  PID 663 and memory marker digest stayed the same. The original 16 MiB
  file retained its SHA-256.
- The 10 GiB disk request returned HTTP 400 `invalid` with the growth-only
  rule. The API and guest still showed the enlarged allocation. The
  original file hash, new data, boot ID, PID and marker still matched.

The [VBOX-023 fixture](../../helpers/VBOX-023/README.md) supplied the
local Python image and temporary release trust root. In the output,
`host` identifies the running controller binary. The standalone hash
above it identifies the unmodified driver and the hash below
`tools.ext4` identifies the guest rebuilt for this commit.
