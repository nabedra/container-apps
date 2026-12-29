# VBOX-004 · BLOCKED

The controller did not report readiness within the fixture's 180 seconds.
The SDK never requested a source sandbox. **Zero of five forks ran.**

[Commands and fixture](../../helpers/VBOX-004/README.md) ·
[Sanitized output and SHA-256 hashes](assets/VBOX-004/run.txt)

On 2026-12-29 the check used `6874b8db85051bc8dfa53e30c527b93401ffa08b`
on one WSL2 x86_64 KVM host with 16 logical CPUs, 23 GiB RAM, Linux
6.18.58.1, systemd 259, Docker 29.1.3 and a sparse 72 GiB XFS volume.
The running controller SHA-256 was
`d4083dd4ea147fc31e7890a3d371fefa4d4783e1abceaa6698183b76e6f8c348`.
The signed bundle used the restored engine and tools from `b27530db2`.
The log labels the guest digest with `-`.

The first registry readiness probe exited 56 before any controller
started. Docker removed the registry. The launcher then used VBOX-003's
readiness wait. One controller fixture ran, starting at load 7.92.
The local release server returned HTTP 200 for the manifest, signature
and sandbox archive. The last machine report was “preparing the sandbox
runtime and default image”. [The fixture](../../helpers/VBOX-023/fixture.py#L56)
raised its readiness error. Host load reached 17.24 while other builds
ran. The output does not establish why preparation took so long.
No registry, sandbox service, sandbox network namespace or fixture mount
remained after cleanup.

The original server, unsaved Chromium field, disk marker and memory
counter went unobserved, as did six distinct first samples, SSH keys,
machine IDs, hostnames and addresses. The independent writes, removal
and surviving values remain unchecked. The disposable generator with
reseeding suppressed never ran, so the control is unverified.

The owner excluded the 20-fork benchmark, 10 ms heartbeat and pause p95.
The [restore fix](../../../ATTEMPTS.md#memory-restore-on-the-same-host)
and this attempt exhausted the record. No check was repeated. A future
authorized check would need a ready default image before running the
five copies and control.
