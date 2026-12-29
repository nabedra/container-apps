# VBOX-023

Run on an isolated Linux x86_64 KVM host with systemd, Docker, the local
`registry:2.8.3` and `busybox:latest` images, passwordless sudo and no
system-wide mkfs.xfs. Keep sandbox runs on this host serial. Fresh clusters
use the same first systemd unit name. Wait for one-minute load below 8.

From the Linux clone with these helpers, use a new build directory.
`proof` holds the [VBOX-024](../VBOX-024/README.md) private XFS tools.
`stage` holds the five release files from `scripts/sandbox/build-runtime`
with this commit's musl guest. The fixture image only needs to be built once.

```bash
export CARGO_BUILD_JOBS=2 CARGO_INCREMENTAL=0
d=docs/testing/1.3.0/daemon/helpers/VBOX-023
bash "$d/build.sh" ../build-023
docker build -t vbox023-python:da3428a54 - < "$d/Dockerfile"
bash "$d/run.sh" ../build-023 "$proof" "$stage" vbox023-python:da3428a54
```

For the recorded run we reused the kernel, engine, notices and static
OpenSSH files from the 1.3.0 build. Starting with an empty build folder
and the static OpenSSH binaries in `$build/tools/bin`, we rebuilt the
tools disk using the cached image of `scripts/sandbox/Dockerfile`.

```bash
target=x86_64-unknown-linux-musl
cargo build --manifest-path guest/Cargo.toml --release --locked --offline --target "$target"
cp "guest/target/$target/release/nca-guest" "$build/"
docker run --network none --rm --user "$(id -u):$(id -g)" \
    -v "$build:/work" -v "$PWD/scripts/sandbox:/scripts:ro" "$builder" bash /scripts/tools
cp "$build/tools.ext4" "$stage/"
```

## Controller fixture

The driver links the daemon as a path dependency. Only unrelated app,
bridge and ingress adapters use existing integration doubles. The runner
tags a local Python image in a temporary loopback registry and calls
VBOX-024's signing helper. As in that record, only temporary executable
copies receive the test public key. The controller runs in its own network
namespace with a private release server and a fresh 16 GiB XFS volume.
The private formatter is enabled after the updates source is declared.

`fixture.controller()` yields a temporary credential in memory for the
SDK at `10.90.23.1:7400`. Use a fresh clone, volume, registry and controller
for each independent check. Keep the same deployment sequence when
reusing the fixture. The runner stops remaining fixture units, unmounts
the volume and removes the registry, temporary tags and signing files on
exit. No cluster credential goes into the evidence.
