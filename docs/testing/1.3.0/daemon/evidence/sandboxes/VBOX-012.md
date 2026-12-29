# VBOX-012 · FAIL

On 2026-12-29, `nca --context local box cp project files-test:/copy`
exited 1. Git 2.53.0 confirmed that `keep.dat` was tracked and `skip.dat`
ignored under the same `*.dat` rule. The check stopped before inspecting
the destination. It captured the exit code but discarded the CLI message.
The CLI fix at `f9062afdc` removed a Git option rejected by check-ignore.
It compiled on Linux. The owner stopped repeat tests. The outstanding
[CLI-only check](../../helpers/VBOX-012/README.md) would confirm that
the destination includes the tracked entry alone.

The [first run](assets/VBOX-012/run.txt) observed all other criteria.

| Check | Observation |
| --- | --- |
| Create, list, read | Both seed files appeared as files of 6 and 8 bytes. Both reads matched every byte. |
| Write and edit | The 30-byte UTF-8 input and 28-byte result matched the expected bytes, including CRLF and LF. Only one match changed. |
| Negative control | Missing old text returned 409. All 28 bytes and the SHA-256 digest stayed identical. |
| Transfers | The SDK and independent v3 client each uploaded and downloaded raw files and a folder. All four round trips matched both directory paths and both files' paths, lengths and SHA-256 hashes in the guest and on return. The files contained 0 and 33,554,432 bytes. |
| Throttled upload | With the sender paused after 1,048,576 bytes, the guest held that many bytes and the first 65,536 matched. |
| Throttled download | After flushing the first 65,536 matching bytes locally, the guest's source file position was 1,884,160 of 33,554,432. |

The Linux clone used `569dd705894dcd7db44a5937b7f3312576f1c81c`.
The [runner](../../helpers/VBOX-012/README.md) used two daemons with
separate network namespaces and 16 GiB XFS volumes on one x86_64 WSL
Linux 6.18.58.1 host, systemd 259, Docker 29.1.3 and load 4.22. The
controller relayed to one worker KVM guest with 1 vCPU, 1 GiB memory
and 2 GiB disk. The fixture used a virtual cable, integration doubles
for app runtime and ingress, and a temporary release trust root. The
output gives SHA-256 hashes for the built driver (first unlabelled hash),
running driver (`host`), CLI, runtime and guest (`-`).
