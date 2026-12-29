# VBOX-017

Use a fresh Linux checkout with the [VBOX-024 prerequisites](../VBOX-024/README.md)
and GDB. Run on a quiet KVM host below load 8. Give the worker four CPUs
on distinct cores. The commands below use the CPU numbers from this run.
Set `PROOF` to the read-only WP0 fixture directory and `STAGE` to the
five runtime files from the build. Carry this helper directory into each
test checkout. Run from the repository root.

```sh
d=docs/testing/1.3.0/daemon/helpers/VBOX-017
build=$(mktemp -d)
bash "$d/build.sh" "$build"
bash "$d/run.sh" "$build" "$PROOF" "$STAGE" 8,10,12,14
```

For the second revision, rebuild and run only the failed KVM case.
It needs no registry, image or signing fixture.

```sh
bash "$d/build.sh" "$build"
bash "$d/run.sh" --kvm-only "$build"
```

The check starts the daemon with the same unrelated app, ingress and network
test adapters as VBOX-024. Each refusal runs in a fresh controller. GDB
supplies `aarch64` to the architecture parser in one process. This assumes
the calling convention and symbol names of the Linux x86_64 debug build.
Private mounts supply a 6.7.12 release string and separately deny read-write
access to KVM. Limiting PATH hides one filesystem tool at a time.

The controller missing mkfs.xfs accepts a pending request and invites
a new worker. Only the worker gets the runtime and a 16 GiB XFS data
volume. The signed release uses the temporary trust fixture of VBOX-024.
The guest runs four loops through the Rust VM API. The check reads CPU
usage from the VM service's cgroup, the kernel's accounting group for
all its threads, over a ten-second interval inside that workload.

Each control restarts the enrolled worker with a different system
reservation. Only one resource falls below the requested reservation.
The check removes each request through the API. Shell traps stop any
remaining test service, unmount the volume and remove the temporary registry
and signing material. Keep only the check output, without local paths.
