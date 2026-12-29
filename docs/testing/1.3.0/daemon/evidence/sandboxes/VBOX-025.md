# VBOX-025 · PASS

On 2026-12-29 one isolated run of
`15285a4b5e132cb7b7a8432a0071f5adb8b97dc7` covered all criteria and
the negative control. No rerun. The controller and two successive workers
ran as separate processes under WSL x86_64 Linux 6.18.58.1, systemd 259
and Docker 29.1.3. The guests used KVM, a private 16 GiB XFS volume,
one CPU, 1 GiB RAM and 2 GiB disks. Initial one-minute load was 5.34.

[Reproduction commands](../../helpers/VBOX-025/README.md) ·
[Sanitized transcript and hashes](assets/VBOX-025/run.txt)

- With no capable machine the sandbox waited and emitted
  `capacity.needed` with `sandbox=true`. The AWS handler selected each
  advertised C7i, M7i, R7i, C8i, M8i, R8i, X8i and I7i type with
  `NestedVirtualization=enabled`. In all eight cases ordinary demand
  selected M7a for amd64 and M7g for arm64, without that option.
- The initial copy uploaded 109 nonzero blocks. Periodic captures
  followed 240.018 and 240.010 seconds apart. The corresponding
  manifest intervals on the monotonic clock were 225.895 and 240.160
  seconds. Save and sleep published manifests after 0.477 and 2.699
  seconds respectively. All five manifests passed readback.
- One guest overwrite replaced exactly 4 MiB at disk offset 432013312.
  Block 103 alone changed among eight aligned file blocks. Comparing
  the entire frozen disks found five changed nonzero blocks including
  that one. Five uploads accounted for them, leaving 105 unchanged.
  The next interval changed only block 0 and uploaded one block,
  leaving 109 unchanged. Neither marker appeared in any ciphertext.
  After the first worker drained and left, a fresh worker fetched
  110 blocks from the named save. The 32 MiB file had the same
  SHA-256 before and after recovery, `195c4e1ec86953778f2de797d3c2fe465e31710296bc1934df6c8f4cb3b00859`.
- The shipped controller policy restricted reads and writes to the
  declared bucket prefix. The metadata fixture counted six controller
  role calls and zero worker role calls. Every authorized transfer
  used a verified 120-second URL scoped to its object and method.
  The worker grant contains per-object encryption material and no
  controller signing secret. Replaying a URL for another bucket
  returned HTTP 403.
- Denying the bucket role produced 16 rejected requests. Save reported
  a local-only snapshot with `stored=false`. Sleep reported storage
  unavailable with no `copied_at`. Both files remained on the worker,
  the disk stayed assigned and drain was refused.

The running driver with the fixture trust root had SHA-256
`d0b8f0e7e0bebc819a19d3bcf99a924147c91db676db7dd03e62736a7dd5a345`.
The first standalone digest in the transcript is the original driver
and the digest marked `-` is the guest. The provider, metadata and S3
endpoints were controlled fixtures. Live AWS return and recovery belong
to VBOX-008.
