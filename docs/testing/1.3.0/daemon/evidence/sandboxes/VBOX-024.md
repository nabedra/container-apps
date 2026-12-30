# VBOX-024 · PASS

The [owner's size decision](../../../README.md#owners-130-size-decision)
accepts the final 1.3.0 binary of 41,206,040 bytes, built from `18ad54a4c`
with the release's own steps on 2026-12-30
([run](https://github.com/nabedra/container-apps/actions/runs/52688704108)).
The original size comparison below was a failure. The runtime evidence and the
two attempts are unchanged.

The final size exceeds the original 40,000,000-byte limit by 1,206,040 bytes.
It supersedes the 41,179,968 bytes that [PERF-001](../performance/PERF-001.md)
measured at `46e0a0fa0` and the earlier size observation below. The signed boot and refusal results still
stand. Both attempts on this record are spent.

## Earlier runtime result

Both Linux guests booted the signed release on 2026-12-29 after the image
converter fix. The first run covers the two rejection controls, ordinary
app and binary size. The second covers only the two failed starts.

[Commands and fixture](../../helpers/VBOX-024/README.md) ·
[First run and hashes](assets/VBOX-024/attempt-1.txt) ·
[Final boots and hashes](assets/VBOX-024/attempt-2.txt)

Two single-node clusters on one WSL x86_64 KVM host used separate network
namespaces and 12 GiB data volumes. The host ran Linux 6.18.58.1, systemd
259 and Docker 29.1.3. The ordinary machine was a Docker container with its
own Docker daemon and no mkfs.xfs.

## Attempt 1 at `5aec701296bc3975624f1b85ec7d6c5d0bcb1aa1`

- Both capable nodes fetched one manifest, signature and 25,358,600-byte
  archive over private HTTPS. The five installed file hashes matched the
  signed manifest on each. Native XFS used the data volume directly.
  The ext4 host mounted an XFS file for its sandbox storage.
- The private registry's default tag moved from `9342a8d97e2d…` to
  `60b3536cdae2…`. Both nodes fetched the original digest. Both then reported
  `Broken pipe (os error 32)`. On ext4, systemd-run reported
  `Failed to start transient service unit: Failed to set unit properties: Invalid argument`.
- The ordinary machine served HTTP 200 from app image 1 with zero sandbox
  archive requests and no runtime directory.
- Flipping one bit in the first archive byte caused a SHA-256 rejection.
  A different signer on the original manifest caused signature rejection
  before the archive request. Neither reached installation, readiness or disk creation.
- The untouched Linux x86_64 release was 37,642,256 bytes, 2,357,744 below
  the 40,000,000-byte ceiling. Its SHA-256 was
  `49c574bdadb46a456e84b3d28c26d68df7efb633322720efad63b9160df38d23`.

## Attempt 2 at `b4997b9ac3bd0e963b9931f74a10c141c846fb5c`

Each fresh host fetched the signed archive once and pulled the same original
digest despite the moved tag. Both started Linux 7.2.8 with systemd as PID 1
and the original image marker. The live engine executable, kernel and tools
disk matched their signed hashes. The guest binary also matched the one
inside the supplied tools disk.

| Host storage | Guest tools | New disk marker | Source SHA-256 before and after |
| --- | --- | --- | --- |
| Native XFS | `/.nca` read-only, touch refused | original → changed | `f317a3a68023…` unchanged |
| ext4 with XFS file | `/.nca` read-only, touch refused | original → changed | `7ac5a9fc992b…` unchanged |

Each local signed manifest used the integration nca. A separate driver called
the public Rust host API since WP1 has no create route. Both used the same
unmodified library at their respective commits. Only executable copies used
to verify fixtures had their embedded public key replaced. The kernel came
from the completed link and strip step. This run covers the staged files
and does not establish a clean end-to-end release build.
