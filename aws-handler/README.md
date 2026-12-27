# Machines, private internet access and disks on AWS

```python
from nabedra_container_apps import Cluster, MachineScale, aws
with Cluster.from_env() as cluster:
    cluster.deploy(MachineScale(min=1, max=20), aws.Machines("m7i.large"), aws.Volumes())
```

This example keeps between one and twenty workers and gives apps encrypted
Amazon EBS disks on demand. Pick the instance type you want to pay for. Each helper runs as
a controller job. For workers without public IPv4 addresses, see [Private workers](#private-workers).

## Give the controllers permission

An IAM role is the set of permissions AWS gives a machine. Attach [machines.json](policies/machines.json)
to the controllers' role for workers and [volumes.json](policies/volumes.json) for disks. Every
controller needs the same permissions. The jobs get temporary credentials and the controller's
region and instance ID at run time. Keep credentials out of scripts, tags and job settings.

* To restrict the role to one cluster, replace `"?*"` **only** on the
  `aws:RequestTag/nca-cluster` and `aws:ResourceTag/nca-cluster` keys with the cluster ID.
  Keep the other tag checks. Reserve the `nca-` tags for these helpers. Someone who can set
  those tags on an unrelated resource could make it look like the cluster's.
* For a worker role, narrow `iam:PassRole` to that role's ARN (its full AWS name).
  The file allows `nca-*` roles. Remove that statement if workers never get a role.
* Before the account's first Spot launch, an administrator may need to run
  `aws iam create-service-linked-role --aws-service-name spot.amazonaws.com` once.
  The controllers do not need permission to create roles.
* For shared storage, give EFS a mount target in each worker zone, allow TCP port 2049
  from the workers and enable DNS in their network. Replace the `file-system/*` ARN
  in both `MakeFoldersWithOurTags` and `TagFoldersBeingMade` with your file system's
  ARN. Keep the `access-point/*` entry. Without shared storage, you can drop the EFS actions.

## Choose workers

The job runs `nca-aws machines`. For a job configured by hand, prefix the variable names
below with `NCA_AWS_`. For example, `NCA_AWS_TYPES=m7i.large,m7i.2xlarge`. Lists use commas.

| Python setting | Variable | What it does |
|---|---|---|
| `types` | `TYPES` | Required. One type or a list. For waiting pods the smallest that fits is tried first, then larger types, then other subnets. |
| `os` | `OS` | Defaults to `ubuntu:24.04`. Looks up the maker's latest matching image for the processor. |
| `ami` | `AMI` | Your machine image ID instead of `os`. Include cloud-init and systemd. |
| `disk` | `DISK` | Encrypted machine disk for images, logs and local data. Defaults to 50 GiB or more when needed. Example `"200Gi"`. |
| `subnets`, `security_groups` | `SUBNETS`, `SECURITY_GROUPS` | Lists of IDs. Default to the controller's network settings. Use subnets in one network and include the zones of existing disks. |
| `private` | `PRIVATE` | Set to `True` for workers without public IPv4 on your existing routes. Supply `subnets` and leave `nat` off. |
| `nat` | `NAT` | Set to `True` for private workers in subnets managed by `aws.Nat`. Off by default. |
| `role` | `ROLE` | Optional instance profile name for workers, for example to pull private images. |
| `spot` | `SPOT` | Set to `True` (`true` in the environment) for cheaper machines AWS can take back. Off by default. |
| `start_script` | `START_SCRIPT` | Optional shell script run as root before Docker starts and the worker joins. Exit with zero to continue. |
| `launch_template` | `LAUNCH_TEMPLATE` | Name or ID of a saved EC2 launch configuration. Explicit settings override its default version, which overrides helper defaults. Its user data runs before your script. |

The image recognises `ubuntu:22.04`, `ubuntu:24.04`, `ubuntu:26.04`, `debian:12`, `debian:13`
and `amazon-linux:2023`. A bare system name selects the newest listed version.
Allow access to system packages, the NCA release and the controllers. The startup script
installs Docker and the network tools if missing. Debian 12 also needs access to
`download.docker.com` for Docker's signed packages because its own Engine is older than
the required 23.0. Custom images need kernel support for WireGuard and bridge filtering.
A failed script or an eight-minute timeout shuts down the worker
and asks EC2 to terminate it. Keep combined user data within EC2's 16 KiB limit.

### Delayed worker events

The handler uses worker-only invitations. It reads the event's machine before and
after a drain and checks the EC2 ownership tags again before termination. The
machine must still be the same drained worker on that instance. A controller,
a host eligible for promotion or an ingress host stays in place. A lost worker
must still be unreachable when its removal is requested.

The earlier [COR-326 redelivery check](tests/test_cor326_idle.py) expects another
terminate and remove after a drain returns HTTP 404. The
[1.2.10 safety rules](../docs/testing/1.2.10/daemon/rubrics/controllers.csv)
in VCTL-006 and VCTL-007 require rejecting stale removal after a promotion
reservation. A 404 cannot establish who owns the instance now. The handler
therefore leaves it running and skips removal. Check the current enrollment
and instance ownership before retiring a host left behind this way.

## Private workers

### Use existing routes

```python
from nabedra_container_apps import Cluster, MachineScale, aws

zones = ["eu-west-1a", "eu-west-1b", "eu-west-1c"]
private = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1", "subnet-0123456789abcdef2"]
groups = ["sg-0123456789abcdef0"]

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=3, max=20, zones=zones),
        aws.Machines("m7i.large", subnets=private, security_groups=groups, private=True),
    )
```

Replace the example IDs and zones with yours. Enable zone placement after all machines
support it and your baseline workers have joined. Each baseline worker counts toward
the limit. To use one zone or keep your current placement policy, omit `zones`.

Give each controller [machines.json](policies/machines.json). The additional reads are
`DescribeRouteTables`, `DescribeNatGateways` and `DescribeVpcEndpoints`. Keep your
gateways, endpoints, firewall rules and routes under your own management. This mode
creates no NAT pool and requires no route write permissions. A separate `aws.Nat`
job stays active until you [retire it](#retire-the-pool).
You can remove those three read permissions from the worker policy if you never
use `private=True`. The EC2 NAT pool still needs its separate policy.

Before each launch, the helper looks up the subnet's zone and checks its
[route table](https://docs.aws.amazon.com/boto3/latest/reference/services/ec2/client/describe_route_tables.html),
using the VPC main table for an implicit association. It skips a subnet with a broken
default route, an EC2 pool route table or a direct internet gateway. It accepts an
active path through an available NAT gateway, a firewall or a private network.
A private-only subnet can use endpoint routes or interface endpoints within the VPC.
If the required zone has no usable subnet, check `cluster.machine_scale.get().problem`.
The helper never substitutes another zone for a required one.

The worker gets a one-use invitation and a new primary network interface with public
IPv4 disabled. A launch template must leave the subnet and zone to the helper, keep
instance metadata enabled and allow termination. Put groups in `security_groups` or
on the primary interface. Remove any public or carrier IP request, fixed address,
existing interface or additional interface from the template.

Check actual access from every zone. A route alone cannot verify a firewall rule,
the source address seen by a partner or access to a private registry. For a required
destination, use a prepared image and a `start_script` that exits with a nonzero
status if a request to your approved HTTPS endpoint fails. Check the observed
source address against your allowlist at that endpoint. Include private access to
dependencies and updates for networks without internet access.

### Use an NCA EC2 NAT pool

```python
from nabedra_container_apps import Cluster, MachineScale, aws

private = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
public = "subnet-0123456789abcdef2"

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Nat(private_subnets=private, public_subnet=public),
        aws.Machines("m7i.large", nat=True),
        aws.Volumes(),
    )
```

Replace the example IDs with your subnets. This starts one EC2 machine to share its
public IPv4 address. It translates outgoing connections from private workers and sends replies
back to the right worker. This is network address translation (NAT). Apps keep calling external
services as usual. Incoming traffic still uses your existing ingress. No AWS NAT Gateway is
created. You pay for the EC2 machines, disks, public addresses and applicable data transfer.

### Start with a new network

The optional [CloudFormation template](nat-network.yaml) creates a virtual private cloud (VPC)
at `10.80.0.0/16` with one public and two private subnets in a single availability zone. It leaves the EC2
machines and their IAM roles to you and NCA. Pick a zone in your region and use a new stack name.

```sh
aws cloudformation deploy --stack-name nca-network --template-file aws-handler/nat-network.yaml \
  --parameter-overrides AvailabilityZone=eu-west-1a
aws cloudformation describe-stacks --stack-name nca-network --query 'Stacks[0].Outputs' --output table
```

Start the controller in `PublicSubnetId`. Use that ID for `public` above and the two
private subnet IDs for `private`. Attach `MachinesSecurityGroupId` to the controller and
use it for workers. This group permits cluster traffic among its members. Give the controller
separate access for administration and incoming requests as needed, and keep those extra groups
off workers by passing `security_groups=[machines_group_id]` to `aws.Machines`.
Set `CreateMachinesSecurityGroup=false` to supply all the groups yourself.
Advertise the controller's private address to workers. Give the controllers the policies below.

### Use an existing network

1. Use one VPC with DNS enabled. Give the public subnet its own route
   table with `0.0.0.0/0` pointing to an attached internet gateway. Keep the main table local only.
2. Create dedicated worker subnets in that VPC with public IPv4 assignment off. Leave them
   implicitly associated with the main table. NCA refuses to take over explicit tables or
   inherited nonlocal routes. Include the zones of any disks you need. Use one subnet for a
   single NAT machine, or leave spare subnets for growth.
3. Put your controllers outside the worker subnets. They need independent access to EC2 and
   the image registry, and TCP access to port 9876 on the NAT machines' private addresses.
   Allow cluster traffic between workers and controllers on TCP and UDP 7400 and UDP 51820.

### Connect NCA

Give each controller [nat.json](policies/nat.json) alongside [machines.json](policies/machines.json).
Narrow the cluster tag conditions to your cluster ID and the subnet permissions to the intended
subnets. Include [volumes.json](policies/volumes.json) if you use `aws.Volumes`.
Deploy once all machines have updated to 1.2.8 or later.

NCA creates the security group, one route table per private subnet and the Ubuntu 24.04
NAT machines. Each gets one public IPv4 address. They run Linux forwarding and a private
health service. They have no worker invite or controller role and do not count towards
`MachineScale`. A worker with `nat=True` waits for a ready route and starts without a public
IPv4 address. Omit `subnets` on that worker helper. If you use a launch template, leave the
subnet and network interface ID unset and specify groups on the single primary interface
or with `security_groups` in the helper. Existing workers stay where they are.

### Size and operate the pool

`aws.Nat` runs `nca-aws nat` on a controller. The job checks the pool about every 30 seconds.
The next check waits for an active run to finish. For manual job declarations prefix the
variable names below with `NCA_AWS_`.

| Python setting | Variable | Default and meaning |
| --- | --- | --- |
| `private_subnets` | `PRIVATE_SUBNETS` | Required list of distinct worker subnets. Use commas in the environment. |
| `public_subnet` | `PUBLIC_SUBNET` | The controller's subnet. Set this explicitly when controllers use different subnets. |
| `instance` | `INSTANCE` | `t3a.micro`. Choose a type available in the public subnet's zone. |
| `min`, `max` | `MIN`, `MAX` | Start at one, grow up to the number of private subnets. Set a lower maximum to limit spend. |
| `autoscale` | `AUTOSCALE` | `True`. Set to `False` for a fixed target of `min`. |
| `target_mbps` | `TARGET_MBPS` | 100 megabits per second per machine, both directions combined. Tune to measured capacity. |
| `remove` | `REMOVE` | `False`. Use `True` only for deliberate teardown. |

Changes to `instance` and custom tags apply to new machines. They leave live connections alone.

Three high readings trigger growth if each machine serves workers and a spare subnet can
use another machine. A high reading means traffic reached the target or Linux used at least
80% of its connection tracking table. New workers prefer the new capacity. A machine with no
worker network interface using its routes can retire after ten quiet minutes across the pool
and a further 90 seconds to let pending placements finish. A lower maximum does not evict busy workers.

**One subnet has one default route.** Scaling leaves occupied subnets on their current machine.
A single busy subnet cannot split its traffic across two machines. Plan the subnet set up front.
All NAT machines run in the chosen public subnet, so a zone outage can interrupt the whole pool.
After a machine fails, connections through it may need to reconnect and its replacement can
have a different public address. This pool does not provide fixed addresses for allowlists.

Read the latest runs with `cluster.jobs.runs.list("aws-nat", limit=5)` and their logs with
`cluster.jobs.runs.logs(run.id)`. A missing health reading suspends new placements on that route.
Check the public subnet route, network access rules, controller permissions and the instance
console if the pool never becomes ready.

### Retire the pool

First stop depending on these routes. Move or drain private workers and change the worker
helper so new workers no longer request this pool. Then deploy
`aws.Nat(private_subnets=private, public_subnet=public, remove=True)` with the original subnet IDs.
**This cuts off remaining connections.** Leave the job running until it reports
`NAT pool removed`. EC2 can take several checks to release network interfaces. Then call
`cluster.jobs.pause("aws-nat")` and `cluster.jobs.remove("aws-nat")` after the last run finishes.
Removing or pausing the job on its own leaves the resources running and billable. Use the same
teardown before changing the set of subnets.
If you also want to remove the optional network stack, retire the pool and remove its other
users, including controllers, before deleting the stack.

## Choose disks

The job runs `nca-aws volumes`. Use the same `NCA_AWS_` prefix.

| Python setting | Variable | What it does |
|---|---|---|
| `efs` | `EFS` | Existing EFS file system ID for shared volumes. Without it only persistent disks are available. |
| `type` | `VOLUME_TYPE` | EBS disk type for new disks. Defaults to `gp3`. |
| `iops`, `throughput` | `IOPS`, `THROUGHPUT` | Operations per second and MiB per second. Defaults come from AWS. |
| `kms_key` | `KMS_KEY` | Encryption key for new disks. Defaults to the account's EBS key. Allow EC2 to use a custom key in its key policy. |

For a persistent create that advertises `can_initialize_ebs`, the helper can authorize one
destructive first format. The AWS client token stays stable across retries. A random
`nca-event` tag identifies the individual create call. The helper checks the encrypted
disk, its origin and tags, and the first attachment to the requested machine before
returning `initialize_ebs`. A disk recovered by tag lookup never receives that permission.

Deleting a persistent volume deletes its EBS disk. Deleting a shared volume removes the access
point and leaves the files under `/nca/<cluster-id>/<volume-id>` on EFS.

## Settings for all jobs

* `tags={"team": "platform"}` (`NCA_AWS_TAGS`, a JSON object) adds your tags to new resources.
* `id` names the job. The defaults are `aws-machines`, `aws-nat` and `aws-volumes`.
* `image` selects your own copy of `ghcr.io/nabedra/nca-aws`. The built-in image updates with
  the cluster. If you set `image`, you manage its updates. Both `id` and `image` are job settings.

## When a request fails

Read `cluster.machine_scale.get().problem`, the waiting pod or the `capacity.failed` event
for worker problems. A failed disk request carries its own reason.

| What the message says | What to change |
|---|---|
| Unknown setting or missing image | Check the named variable and the job's image version. Upgrade NCA or pass `image=` for a build without the built-in image. |
| Missing region, credentials or permission | Check the controllers' EC2 role and the named action. For `iam:PassRole`, check the role inside the worker profile. |
| Unknown type, image, template, profile, subnet or group | Check the spelling and region. Match the processor and network to the selected type and subnet. |
| No matching type, zone or label | Add a larger type or a subnet in the disk's zone. Supply labelled workers separately or remove the app's label requirement. |
| No free addresses or unavailable capacity | Add subnets or types. For a Spot shortage, try on-demand workers. |
| vCPU, disk or access point quota reached | Free capacity or request a higher AWS service quota. For a machine's attachment limit use fewer disks or a different type. |
| Worker never joined | Check the last step reported from its console. Correct the script, package access or route to the controllers. Unchanged settings pause launches for that need for up to 30 minutes. |
| Missing shared file system | Set `efs=` to an existing file system in the same region. |

The cluster retries temporary connection, throttling and server failures. It asks again about
an open shortage every ten minutes. For an unfamiliar AWS refusal, use its code and message.

## Replace one helper

Keep the other helpers in the deploy. Replace the one you want to change with an infrastructure
`Job` and give it `aws_role=True` if it needs the controllers' credentials. Only one handler can
own an event. The machine events are `capacity.needed`, `machine.idle` and `machine.lost`.
The disk events are `volume.create`, `volume.attach`, `volume.detach`, `volume.resize` and
`volume.delete`. See the [event and response contract](../docs/api/v3.md).
