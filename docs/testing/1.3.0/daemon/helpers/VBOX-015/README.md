# VBOX-015

Use the [VBOX-023 build and host prerequisites](../VBOX-023/README.md),
including its guest tools build at the commit under test. Keep the same
private XFS tools, fresh runtime stage and local Python image. Use the
VBOX-023 build script with a fresh driver directory. Run only this
record in the KVM slot, with one-minute load below 8.

```bash
d=docs/testing/1.3.0/daemon/helpers
bash "$d/VBOX-023/build.sh" ../build-015
bash "$d/VBOX-015/run.sh" ../build-015 "$proof" "$stage" vbox023-python:da3428a54
```

The wrapper gives the controller an 80 GiB sparse XFS volume. A guest
service accepts one connection, closes its listener and answers on that
connection before, during and after the operation. The host samples it
at one-second intervals while the SDK requests the resize. The service
reserves over 20 GiB of ext4 blocks, writes and syncs a 4 KiB random
tail beyond 20 GiB and reads it back through a new file descriptor.
The host records a digest of the memory marker and the original file's
SHA-256, with the boot ID and service PID.
