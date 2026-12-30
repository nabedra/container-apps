# VBOX-008

Use a private Linux clone at `18ad54a4c7f9b506beed43abecf568f2f8ca9390`,
the commit that `BASE` in `ec2.py` names, with this directory copied in.
The runner refuses another commit. The local
runner needs AWS CLI and boto3 1.45.8. Set `runtime` to the guest runtime
from `scripts/sandbox/build-runtime` and `settings_root` to the directory
containing the two Nabedra repositories with approved AWS settings. Use
the same small Python image as VBOX-023 and local `registry:2.8.3`.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-008
d=$(mktemp -d)
bash "$h/build.sh" "$d/build"
docker save vbox023-python:da3428a54 registry:2.8.3 |
    zstd -1 --quiet -T1 -o "$d/images.tar.zst"
tar -cf "$d/stage.tar" -C "$d" images.tar.zst \
    -C "$d/build/target/debug" nca vbox008 \
    -C "$runtime" NOTICE vmlinux tools.ext4 cloud-hypervisor ch-remote
python3 -I -B -u "$h/ec2.py" "$settings_root" "$d/stage.tar" "$d/out"
```

The runner uses [WP0](../../../../1.3.0-wp0/daemon/helpers/VPROOF-002/ec2.py)
for account checks and [scripts/aws/check](../../../../../../scripts/aws/check)
for budget, tagging, launch, timers, collection, ledger and cleanup. It
allows three on-demand m8i.xlarge hosts with nested KVM, 80 GiB gp3 each,
45 minutes at most. A live EC2 worker return and recovery need separate
machines. The runner stages only the SDK, test helpers, public release
inputs, local binaries and images. Each EC2 instance uses the test machine
profile. The controller checks EC2 identities against the launch tags and
private addresses and follows each instance by ID through termination.

The controller and workers use the daemon library with integration endpoints,
a private signed release and fake app runtime and ingress. The worker bridge
uses the VBOX-013 LinuxNet policy adapter. The cluster uses a VBOX-025
S3-compatible receiver on the controller reached over SSH loopback forwarding.
Only the signing fixture sees synthetic role credentials. This checks live
EC2 hosts with a controlled store. It cannot verify S3 access on AWS.
The test helper role lacks the sandbox object prefix and nested instance
types. The provider here listens for a new `machine.idle` event after
the final copies, checks the instance, drains the worker, requests its
own EC2 shutdown under the runner's termination policy, confirms termination
and removes the worker. This custom responder does not exercise the stock
`aws.Machines` launcher or its termination permissions.

The guest syncs one numbered timestamp per second for eleven minutes
and keeps writing through the 60-second isolation. Two independent SSH
processes sample the systemd units and read the virtual disks with
`debugfs`. Only SSH remains between the isolated host and its controller.
Fencing kills the worker and stops its hypervisor before forced removal.
Compare the recovered data with the observed prefix and measure its age
at that fence. The first worker then restarts with its old local state
while the replacement writes. For the later wake and snapshot checks,
a fresh enrollment uses a second empty XFS filesystem on that first
instance. For the control, enable spare capacity on the controller and
observe two 20-second windows with the idle threshold set to 15 seconds,
then end the worker permanently and check its sandbox record.

If a step fails, `diagnose` prints the error, the sandboxes and machines
with their reasons, and the engine units of both workers with their results
and journal. No observation depends on it.
