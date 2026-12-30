# TSBOX-001

The usual place is the [shared EC2 runner](../../../../daemon/helpers/shared-ec2/README.md): about 10 minutes and
$0.08, packaging included. From the root of a pushed clone:

```bash
h=docs/testing/1.3.0; t=$h/sdk/typescript/helpers/TSBOX-001; image=ghcr.io/nabedra/nca-sandbox:pyimport-local
python3 -I -B -u $h/daemon/helpers/shared-ec2/run.py "$settings_root" --record TSBOX-001 --out ../out \
    --image $image --package nodejs --package npm --package python3-cryptography \
    --build $h/daemon/helpers/VBOX-019/build.sh -- \
    "OFFLINE= bash $t/package.sh ../package && bash $t/run.sh ../build ../proof ../stage $image ../package/project"
```

On the laptop it needs an exclusive KVM and ingress slot, the
[VBOX-019 host and signing prerequisites](../../../../daemon/helpers/VBOX-019/README.md), Node 22, TypeScript 5.9.3 in
the offline npm cache (leave `OFFLINE=` out) and the system Python with cryptography.

`run.sh ... boot` is a dry run without any assertion of the record: the default image boots, and two fresh guests held
to 10% of a CPU make the first Matplotlib import, one with the image's font list and one without it.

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
the controller's own metadata to check generated IDs and times, and
the options it stored for each sandbox, since no result returns
`internet` or `connects_to`. At the end it gives both sleeping guests
the saved memory of another CPU model. They start from their disks,
which fills `restarted_at`.
Every value is compared under its own name. `DIFFERS` prints the name
with both values, `UNEXPECTED` a value that both SDKs share but the
record does not expect, and the check goes on and fails at the end.
For the Python cells both SDKs also read the same command, which tells
a difference of the guests from one of the SDKs. A control gives the
comparison two different cells and one changed field at a time, and
fails unless exactly those names come back.

A quota keeps two requests pending long enough to get handles under
another team's grant. After removal, the protected team gets the
same names. The old handles let both clients attempt a real command
even if a new lookup is denied. Only stdout from the two scripts
belongs in the evidence. Keep private keys, session links, tokens and
the temporary working directories out of it.
