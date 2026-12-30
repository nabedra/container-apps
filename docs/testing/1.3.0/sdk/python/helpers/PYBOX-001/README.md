# PYBOX-001

One untimed pass of [the Python record](../../rubrics/sandboxes.csv) against
`e852f1af8b0b1091a5d71bcf1bdc27b2e21b96b5`. The workspace must have this
revision available on an origin branch. Use a fresh Linux clone on the Linux
filesystem, detach at that revision and overlay this helper directory.

The original sandbox and five live copies require 12 logical CPUs and
24 GiB before the controller and host. Use one nested m8i.4xlarge. The
runner retains the VBOX-001 ledger, tag, budget, identity, lifetime and
cleanup checks. It caps the run at 40 minutes with 256 GiB gp3 and $1.20/h
reserved for compute. It refuses to launch alongside another test machine.
The on-demand runner setting selects the machine type only.

Use a Python interpreter with boto3 1.45.8 for `PYTHON`. The AWS CLI must be
on PATH. Set `settings_root` to the parent of the two Nabedra repositories
containing the approved settings. Supply `runtime` from the Linux amd64
runtime build. Use the local sandbox image from `scripts/sandbox/image`.
Run from the root of the clone under bash. This reproduces the recorded
build with the AWS helper image missing. A release-equivalent build must
set `NCA_AWS_IMAGE` to the matching repository and digest before compiling
the driver. See the [build finding](../../evidence/sandboxes/PYBOX-001.md).

```bash
h=docs/testing/1.3.0/sdk/python/helpers/PYBOX-001
d=$(mktemp -d)
unset NCA_AWS_IMAGE  # recorded fixture
bash docs/testing/1.3.0/daemon/helpers/VBOX-001/build.sh "$d/build"
mkdir "$d/archive"
cp "$d/build/target/release/"{vbox001,nca} "$d/archive/"
cp "$runtime/"{NOTICE,vmlinux,tools.ext4,cloud-hypervisor,ch-remote} "$d/archive/"
docker save --platform linux/amd64 hello-world:latest -o "$d/archive/hello-world.tar"
docker save ghcr.io/nabedra/nca-sandbox:wp7-local registry:2.8.3 busybox:latest |
    zstd -1 --quiet -T1 -o "$d/archive/images.tar.zst"
tar -C "$d/archive" -cf "$d/stage.tar" images.tar.zst hello-world.tar nca vbox001 \
    NOTICE vmlinux tools.ext4 cloud-hypervisor ch-remote
export PYTHON
bash "$h/run.sh" "$settings_root" "$d/stage.tar" "$d/out"
```

The VBOX-001 driver starts one controller using VBOX-023's temporary
release and VBOX-024's signing procedure. The instance installs the
Playwright client. Chromium runs inside the guest. The SDK talks to the
daemon over HTTPS and metadata is compared to the v3 Unix socket.
The app runtime and ingress use integration doubles. The checks inspect
deployment changes and returned URLs, with no AWS worker, public DNS,
certificate order or S3 storage operation. The local snapshot precedes
the optional bucket declaration.

The examples use a private Git shop, an offline npm agent fixture and
test HTTPS endpoints reached through the actual proxy and firewall.
A private network namespace has no route to real public services or
instance metadata. Disposable values stay in the receiving process and
the isolated cluster. Evidence excludes response secrets, URL proofs,
login details and command transcripts. To exercise command authorization
independently of lookup, the control constructs a sandbox handle with
the owner's v3 metadata and the other team's transport.

Section 4 says the Internet list contains “only these” destinations,
but the example expects the unlisted `api.github.com` to work.
Retain the exact list. The narrower access rule wins. Substituting a
secret on an allowed connection cannot authorize a different destination.
The helper records that curl result and also verifies authentication on
the listed `github.com` host. Review the observed example separately.
