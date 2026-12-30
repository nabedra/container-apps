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

For `nca box cp` the project folder ignores `*.dat` and `build/`. Git
tracks three matching files anyway, one of them inside the ignored folder.
Four matching files stay ignored, one with a `*` in its name that also
matches a tracked file. Compare every path, size and SHA-256 digest in the
guest with the folder minus the ignored files and `.git`. As the control,
send a tar of the same folder through the v3 route, which has no ignore
rules: the same comparison must then report all four ignored files. The
SDK cannot be the control. Its folder upload applies `.gitignore` too. The check prints the
CLI's message with the work directory replaced. The negative edit supplies
absent text and compares the entire file with the expected bytes after the
refusal.

## CLI copy alone

Prefix the last command with `ONLY=cli` to run only this case in the same
two-machine fixture. It skips the seed files and the 32 MiB transfers.
