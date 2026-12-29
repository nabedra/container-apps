# TSBOX-001

Use an isolated Linux checkout, an exclusive KVM and ingress slot and
the [VBOX-019 host and signing prerequisites](../../../../daemon/helpers/VBOX-019/README.md).
The project uses Node 22, TypeScript 5.9.3, the offline npm and Cargo caches
and the system Python with cryptography. The Docker host must have the
Ubuntu sandbox image, BusyBox and registry 2.8.3. Allow space for a
sparse 144 GiB XFS filesystem. Run once from the clone root, using
new build and package directories outside the checkout.

```bash
h=docs/testing/1.3.0/sdk/typescript/helpers/TSBOX-001
d=docs/testing/1.3.0/daemon/helpers/VBOX-019
bash "$d/build.sh" ../build
bash "$h/package.sh" ../package
bash "$h/run.sh" ../build "$proof" "$stage" ghcr.io/nabedra/nca-sandbox:wp7-local ../package/project
```

The packaged client runs in a new npm project. The plan snippet is
extracted verbatim and exported for inspection. The fixture adds a
project in `/app` to the default image. The launcher uses VBOX-003's
private mounts and network, VBOX-019's local certificate authority and
ingress, VBOX-013's bridge and VBOX-024's temporary release signing.
The app runtime uses the integration double. Sandbox VMs, network
policy and ingress run locally. The controller gets 600 seconds to
prepare the runtime and default image.

The Python driver sends operations to Node through a private pipe.
It compares returned values and effects on equivalent guests, using
the controller's own metadata to check generated IDs and times.
A quota keeps two requests pending long enough to get handles under
another team's grant. After removal, the protected team gets the
same names. The old handles let both clients attempt a real command
even if a new lookup is denied. Only stdout from the two scripts
belongs in the evidence. Keep private keys, session links, tokens and
the temporary working directories out of it.
