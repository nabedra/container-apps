# PYBOX-001

One untimed pass of [the Python record](../../rubrics/sandboxes.csv) on one
EC2 machine of the [shared runner](../../../../daemon/helpers/shared-ec2/README.md).
The original sandbox and five live copies need 12 logical CPUs and 24 GiB
beside the controller, so the pass takes an m8i.4xlarge. Push first. From the
root of a clone in WSL:

```bash
h=docs/testing/1.3.0/sdk/python/helpers/PYBOX-001
runner=docs/testing/1.3.0/daemon/helpers/shared-ec2/run.py
common=(--record PYBOX-001 --commit HEAD --package docker-buildx --build $h/build.sh
    --image ghcr.io/nabedra/nca-sandbox:wp7-local --image hello-world:latest)
arguments="../build ../proof ../stage ghcr.io/nabedra/nca-sandbox:wp7-local"
# The fixture alone. It ends before the first example.
python3 -I -B -u $runner "$settings_root" "${common[@]}" --minutes 35 --out ~/out/dry -- \
    "bash $h/run.sh $arguments dry"
# The record.
python3 -I -B -u $runner "$settings_root" "${common[@]}" --type m8i.4xlarge --disk 256 --minutes 40 \
    --out ~/out/all -- "bash $h/run.sh $arguments all"
```

## The build

`build.sh` follows the release workflow. It builds `aws-handler/` of the commit
with the builder, platforms and flags of `scripts/release/publish_image.sh`,
pulls the result by its digest, looks for `nca-aws` in it and compiles with that
reference in `NCA_AWS_IMAGE` and the release profile of `daemon/Cargo.toml`.
It then finds the reference in both programs. Three things differ from a release:

- The image goes to a registry on the machine at `127.0.0.1:5011`. Nothing is
  published. The product accepts any repository with a digest.
- The controller is an external driver around the same library, with the app
  runtime double, and Ubuntu 26.04 builds it.
- A temporary key signs the sandbox runtime, so the trust root is replaced in
  copies of the programs.

## What is real and what is not

The API, SDK, bridge, firewall, web proxy, KVM guests and public ingress are the
product's. The app runtime is a double: it starts no container, so the AWS
helper and the app `db` never run. The domain's wildcard certificate comes from
a local authority through `certificates.add`. No public DNS answers.

The examples use a private Git shop, an offline npm agent fixture and test HTTPS
endpoints reached through the actual proxy and firewall. Disposable values stay
in the receiving process and the isolated cluster. Evidence excludes response
secrets, URL proofs, login details and command transcripts. Error texts are
printed with any URL proof removed. To exercise command authorization
independently of lookup, the control constructs a sandbox handle with the
owner's v3 metadata and the other team's transport.

## No extra EC2 machine

`MachineScale(min=1)` counts workers and leaves controllers out
(`staying_of` in `daemon/src/state/shortage.rs`). On this cluster of one
controller it therefore asks for one machine at once. Four things keep that
request inside: the runtime double starts no helper, the private network has no
route to AWS or the instance metadata (checked before the first deployment), the
role of the test machines has no `ec2:RunInstances`, and the check reads the
number of machines after each deployment.

## The allowed list

`internet` holds "only these" destinations. The published example left out
`api.github.com` and still expected it to answer. The rule stays and the example
now names that host. The check runs the published lines and adds two controls:
a host beside the listed names and a second port of the listed address, both of
which answer the machine itself, must stay closed to the guest.
