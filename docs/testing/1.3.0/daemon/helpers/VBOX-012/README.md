# VBOX-012

Use the [VBOX-005 prerequisites](../VBOX-005/README.md), Git, and an
exclusive KVM slot. From a fresh Linux clone with the matching staged
runtime and private XFS tools, run

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-005/build.sh" ../build-012
bash "$h/VBOX-012/run.sh" ../build-012 "$proof" "$stage" vbox023-python:da3428a54
```

The launcher reuses the VBOX-005 driver, machine setup and worker
context. Only the VBOX-012 entry point runs. The SDK connects to the
controller over TLS. The CLI and independent v3 HTTP client use its
Unix socket. The check requires a separate worker for the guest.

The generated binary contains 8,192 numbered blocks of 4,096 bytes.
Compare the relative directories, sizes and SHA-256 digests at the
source, in the guest and on return. Use both raw files and a tar archive
with each client. The independent v3 client reads tar members in memory.

Pause the v3 file PUT after 1 MiB and read the first 64 KiB in the
guest. Pause the GET after flushing 64 KiB to the destination and read
the open source file's position from the guest's `/proc`. Both transfers
must show the correct prefix while the sender still has bytes remaining.
Then finish the transfer in 64 KiB blocks with 2 ms pauses.

For `nca box cp`, both files match `*.dat`. Git tracks one explicitly and
confirms the other is ignored. The negative edit supplies absent text and
compares the entire file with the expected bytes after the refusal.

## CLI-only diagnosis

The commands above reproduce the full first run. For the remaining
attempt, use a fresh clone and the same build and runner. In the tester's
copy of `check.py`, omit `reference = fixture()`, create the guest without
`files=SEED`, and replace the case loop in `main()` with `cli(box)`. Keep
the placement assertion and Git prechecks. Log only known error categories
from the CLI if it fails. The raw stderr may contain machine paths.
