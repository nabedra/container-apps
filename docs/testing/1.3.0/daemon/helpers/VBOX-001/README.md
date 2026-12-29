# VBOX-001

One nested `m8i.8xlarge` runs the isolated controller, Docker and 20 guests.
Use the repository AWS test account and a new private Linux build directory.
The test needs at least 32 available on-demand vCPUs in us-east-1.
Run timed checks one at a time. This record uses AWS at the owner's request.

In an isolated Linux clone, detach at `46e0a0fa09eb114663b0cc013a6116b4f677f8db`
and copy the current VBOX-001 helper directory into place.
Set `runtime` to the five files produced by `scripts/sandbox/build-runtime`
for this guest. Use the local Linux amd64 sandbox image from
`scripts/sandbox/image`, `registry:2.8.3`, `busybox:latest` and
`hello-world:latest`. The latter runs from a saved archive inside the
guest, keeping the controller and guests offline. The local AWS CLI
and Python with boto3 1.45.8 need access to the test account. The first
argument to ec2.py is the parent of the two Nabedra repositories that
hold the approved test settings.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-001
d=$(mktemp -d)
bash "$h/build.sh" "$d/build"
mkdir "$d/archive"
cp "$d/build/target/release/"{vbox001,nca} "$d/archive/"
cp "$runtime/"{NOTICE,vmlinux,tools.ext4,cloud-hypervisor,ch-remote} "$d/archive/"
docker save --platform linux/amd64 hello-world:latest -o "$d/archive/hello-world.tar"
docker save ghcr.io/nabedra/nca-sandbox:wp7-local registry:2.8.3 busybox:latest |
    zstd -1 --quiet -T1 -o "$d/archive/images.tar.zst"
tar -C "$d/archive" -cf "$d/stage.tar" images.tar.zst hello-world.tar nca vbox001 \
    NOTICE vmlinux tools.ext4 cloud-hypervisor ch-remote
python3 -I -B -u "$h/ec2.py" "$settings_root" "$d/stage.tar" "$d/out"
```

The runner uses [WP0](../../../../1.3.0-wp0/daemon/helpers/VPROOF-002/ec2.py)
for identity and account checks and the repository runner for launch,
the ledger, timeout, collection and termination. It allows one on-demand
instance with a 256 GiB gp3 disk. The conservative compute allowance
is $2.40 per hour. It verifies the instance ended, checks for leftover
volumes and deletes only this run's temporary S3 data. Keep the ledger.

The external driver uses the daemon library, VBOX-023 controller setup
and VBOX-024 private release signing. Only the instance creates the
temporary signing material. The running controller has the test trust
root. The app runtime and ingress proxy are doubles. The private network
uses an ip-created bridge and the daemon's LinuxNet policy implementation.
The default disk must be cached and the policy table present before
timing. The guest checks include the live VM source filter.

The SDK starts one guest per call at 1 CPU, 3 GiB RAM and 8 GiB disk.
A monotonic clock spans create through the complete command reply with
a unique marker, root check and boot ID. The first group removes each
guest before continuing. Twenty independent clients start behind a
barrier in the second group. Both use the nearest rank for p95.
One guest per group runs the tools after its timed command. The control
registry serves an exported BusyBox filesystem with an added file and
holds back its new layer for two seconds. Its GET and release timestamps
must fall within the timed control call.
