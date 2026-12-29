# VBOX-024

Run from the root of a fresh Linux clone. The check needs systemd, KVM, Docker,
loop devices, XFS, OpenSSL, zstd, strace, Python, the Rust toolchain, passwordless sudo and
the images used by the 1.2.12 live harness, plus registry:2.8.3 and busybox:latest.
The host in this run has mkfs.ext4 and no global mkfs.xfs. Give the check the
read-only WP0 fixture directory containing rootfs.ext4, SHA256SUMS and the
private tools tree from VPROOF-001. STAGE is the directory of the five files
from scripts/sandbox/build-runtime, before packaging.

```sh
d=docs/testing/1.3.0/daemon/helpers/VBOX-024
work=$(mktemp -d /var/tmp/vbox024.XXXXXXXX)/work
build=$(mktemp -d)
(cd daemon && cargo build --locked --release --bin nca -j 3)
wc -c daemon/target/release/nca
sha256sum daemon/target/release/nca
bash "$d/build.sh" "$build"
bash "$d/image.sh" "$work" "$PROOF"
bash "$d/prepare.sh" "$work" "$STAGE" "$build/target/debug/nca" "$build/target/debug/vbox024"
bash "$d/run.sh" "$work" ordinary
bash "$d/run.sh" "$work" corrupt untrusted
bash "$d/run.sh" "$work" xfs
bash "$d/run.sh" "$work" ext4
sudo -n bash "$d/inspect.sh" "$work"
bash "$d/run.sh" "$work" cleanup
```

The two network namespaces use separate data volumes and the same host's systemd,
KVM and Docker. Each declares the HTTPS source before exposing mkfs.xfs through
PATH. The driver uses Node, the Unix admin client, and the WP1 Rust sandbox API.
Only the unrelated regular app scheduler, ingress and network adapters are fakes.
The ordinary app uses its own live Docker machine. The integration executables
are copies with the embedded release public key replaced by an ephemeral public
key. The release-size comparison always uses the untouched release build.

For converter diagnostics on a first invocation, prefix the unshare command in
run.sh with `strace -f -qq -e trace=write,writev --trace-fds=2 -s 220`.
Keep only service configuration errors. Never publish keys, machine logs or the
working directory. Collect the local registry's successful manifest request paths
before cleanup. The signed digest must be different from the new default tag.
Use inspect.sh after either outcome to compare installed files offline. This
reads the host volumes without opening any guest filesystem.

For the recorded diagnostic, keep the first work directory until both
attempts are complete. At the second revision, reuse the build directory
and run only the two failed boots with fresh volumes and the same registry,
archive and signing identity.

```sh
bash "$d/build.sh" "$build"
bash "$d/diagnostic.sh" "$work" "$build"
bash "$d/run.sh" "$work" cleanup
```
