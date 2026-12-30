# VBOX-022

Start at the repository root in an isolated Linux clone with both commits
available. Use a fresh private build directory on the Linux filesystem.
The [1.3.0 reading](../../../README.md) calls this a branch rehearsal
while a published 1.2 tag is unavailable.

Use WSL Ubuntu on x86_64 with KVM, systemd, Docker, the Rust cache,
passwordless sudo, Linux loop and XFS support, e2fsprogs, zstd and
OpenSSL. The images are `nca-live-machine:1` from `scripts/live`,
`registry:2.8.3`, `busybox:stable`, `python:3.11-slim-bookworm` and
the [VBOX-023 Python fixture](../VBOX-023/README.md). Provide the staged
five runtime files and the [private XFS tools](../VBOX-024/README.md).
Keep other timed checks and builds off the laptop for the run.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-022
build=$(mktemp -d)
bash "$h/build.sh" "$build"
bash "$h/run.sh" "$build" "$proof" "$stage" >"$build/run.txt" 2>&1
```

The candidate defaults to the current commit. If the candidate changes
after a build and **before the first run**, check out the corrected
candidate with this helper available, then use
`REUSE_BASE=1 bash "$h/build.sh" "$build"`. Keep the initial 1.2.12
revision, SDK, signing identity and Cargo cache. This rebuilds both
1.3 versions. Check for changes in `guest/` and refresh the staged
runtime when necessary. Record the exact source revisions and hashes.

The build script archives the two source revisions and uses one Cargo
target directory. Each release build trusts one temporary key and
uses a 60-second scheduled interval as in VUPD-002. The release profile
uses 16 codegen units without cross-crate LTO. The higher fixture
changes the package version to 1.3.1. The runtime has a fresh installation
per release, with identical compatible engine bytes. The engine check
compares the executable inode with the expected version's installation.

The [update fixture](../../../../1.2.4/daemon/helpers/shared/final/README.md)
creates a fresh five-machine cluster with a private HTTPS source and
registry. Only worker 4 gets the formatting tools and a 20 GiB XFS
mount. Every machine runs the production daemon, network stack and
Docker engine under its own systemd. The source serves at 8 MB/s.
The only update actions are the initial source declaration and two
changes to the files offered there. The status reader polls every 200 ms.

Run the fixture's HTTP clients from a visitor and the ingress machine
against a route and a remote pod. Its deploy client uses the archived
1.2.12 SDK and rotates changed declarations over five apps, matching
VUPD-001. All clients start before publication. Keep the whole interval,
including the wait for discovery, with timestamps in monotonic seconds.
The server in each guest stores a random marker only in its process.
The incompatible wake changes the saved CPU description after sleep
without touching the guest disk, memory image or running host CPU.

Only retain the sanitized run output and `*.tsv.gz` samples. Remove
the private build directory after the run. The runner removes its
Docker cluster and unmounts XFS on exit.
