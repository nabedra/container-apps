# VBOX-002 · BLOCKED

On 2026-12-29 the worker reported `ready`, then the first
`sandboxes.create` returned HTTP 409. No command started. The helper
exited 1 on setup and the cluster was removed. This was the only live
run and used the remaining attempt.

[Output, SHA-256 digests and source requests](assets/VBOX-002/run.txt) ·
[Build and run commands](../../helpers/VBOX-002/README.md)

Three controllers and one worker ran 1.3.0 from
`ead859b76bcee51412cb0eba78c53560b1c12099` on separate Docker machines
in x86_64 WSL Ubuntu. Each had four CPUs and 5 GiB RAM. The worker
used systemd 257, a 16 GiB XFS volume and KVM. Its group database
resolved device group 991 with mode 660. The Python SDK requested
one CPU, 1 GiB RAM and a 2 GiB disk.

The worker fetched the manifest, signature and runtime archive once
each with HTTP 200. Its status moved from missing XFS tools through
preparing the runtime and default image to ready. The worker journal
matched none of the helper's failure categories, including the systemd
group error seen in VBOX-022. The saved output identifies the create
call and status but gives no reason for the conflict.

The next check needs a successful guest creation with the conflict
reason captured if setup fails. Client death, leader replacement,
the signed 1.3.1 fixture update, byte and stream recovery, exit 17,
single execution, both listings, fresh replay, the 17 MiB command's
16 MiB retained suffix and the offset-zero control all remain unobserved.
