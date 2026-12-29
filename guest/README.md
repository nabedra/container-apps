# Guest runtime

On x86_64 Linux with Docker, curl and the repository Rust toolchain, run

```sh
rustup target add x86_64-unknown-linux-musl
JOBS=4 scripts/sandbox/build-runtime /tmp/nca-runtime
```

The output directory must be empty. The release builder signs the archive containing
`cloud-hypervisor`, `ch-remote`, `vmlinux`, `tools.ext4` and `NOTICE`. Source hashes
are in the build script. The isolated builder uses a pinned Alpine image and package
versions. A missing package version fails the build. Refresh the pins together.

The kernel starts with `root=/dev/vdb ro rootfstype=ext4 rootwait init=/nca-guest net.ifnames=0`.
Attach the owner's writable raw ext4 volume first, and attach `tools.ext4` read-only
second. The guest pivots to the first volume and leaves the tools at `/.nca`.
It runs the image's systemd as PID 1 if present, or reaps orphaned processes itself.
The static OpenSSH binaries in `/.nca/bin` are for per-session use. No SSH listener
or prebuilt keys are installed. A shell is available even on a minimal image.

## Guest protocol v1

The host opens one connection per request to vsock port 7401. After the engine's
`CONNECT 7401\n` handshake, each frame is a big-endian unsigned 32-bit length followed
by that many bytes of UTF-8 JSON, from 1 through 65,536. Version and operation
are mandatory. Unknown request fields are rejected. Only host CID 2 is accepted.

```json
{"v":1,"op":"configure","id":"sb_0123456789ab","hostname":"build","ip":"10.0.0.2","prefix":24,"gateway":"10.0.0.1","dns":["10.0.0.1"],"mtu":1500,"env":{}}
{"v":1,"op":"ready"}
```

Configure before the first command. Omit all network fields for a guest with only
loopback. An optional environment map supplies defaults for commands. Ready means
commands are available while system services may still be starting.

```json
{"v":1,"op":"exec","argv":["/bin/sh","-c","printf ok"],"cwd":"/"}
{"v":1,"op":"stdout","data":"b2s="}
{"v":1,"op":"exit","code":0}
```

Output frames use standard padded Base64 with `stdout` or `stderr`. A signal produces
exit status 128 plus its number. A disconnected command continues draining its pipes.
`sync` returns `synced` after syncing filesystems. After the engine exposes new capacity,
`resize` brings CPUs online and grows ext4 to the device size, then returns `resized`.
Memory comes online through the kernel. Errors use `op=error` with a `message` string.
