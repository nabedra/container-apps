# AWS handler

The reference handler for running Nabedra Container Apps on AWS. Deployed as an infrastructure job, it turns cluster events into AWS calls:

| Event | What it does | Answer |
|---|---|---|
| `capacity.needed` | Launches EC2 instances with a `machines.invite()` bootstrap as user data; they join as workers. For `reason` `"min"` it launches `needed` instances of the first instance type, less its own launches that the cluster does not count yet (booted, not joined and not in `joining`), so a repeated floor event does not launch the same machines twice. For `reason` `"pending"` it launches the count it computes from `requested`. Either way it never launches more than `room` less those launches, and nothing when that is 0 or less. With `room` null (no `MachineScale`) there is no such limit. | (the joins) |
| `machine.idle` | Drains the machine, terminates its instance, removes the machine. When the cluster refuses the drain, the instance keeps running and nothing is removed. | (the removal) |
| `volume.create` | Persistent: creates a gp3 EBS volume in the slot's zone and attaches it. Shared: creates an EFS access point for `/nca/<cluster>/<volume-id>`. | `volumes.done(request_id)` |
| `volume.attach` | Attaches the EBS volume to the instance. | `volumes.done(request_id)` |
| `volume.detach` | Detaches it (forced when the event says `force`). | `volumes.done(request_id)` |
| `volume.resize` | Grows the EBS volume and waits until AWS reports the new size. | `volumes.done(request_id)` |
| `volume.delete` | Detaches and deletes the EBS volume, or deletes the access point. | `volumes.done(request_id)` |

A request AWS refuses for good (quota, bad zone, unsupported size) is answered with
`volumes.failed()`; anything else makes the run exit non-zero and the cluster runs it again.

## Idempotency

An unanswered request can arrive more than once. The handler reconciles against
cluster membership and provider state before retrying.

- Instances carry `nca-cluster`, `nca-shortage` and `nca-event`. The handler checks
  for the event tag and counts pending joins. The EC2 client token incorporates the
  cluster, shortage, observed fleet size including joins, and launch count.
- New workers receive the label `nca-launched-by=aws-handler`. If a placement request
  needs any other label, the handler logs the mismatch and skips the launch.
- EBS volumes and EFS access points use `nca-cluster` and `nca-volume` for discovery.
  The create token derives from the cluster and the stable request ID. EBS volumes
  also carry the `nca-request` tag.
- Attach, detach and delete check current provider state. A missing resource
  satisfies a delete request.
- Idle removal checks the cluster and shortage tags before terminating an instance. The
  machine bounds belong to the cluster: it never reports a machine its `MachineScale` floor
  needs, and it refuses a drain that would go below the floor.
- A redelivered event launches nothing new.

The local provider rehearsal uses simulated AWS responses. Live EC2, EBS and EFS
convergence remains a release prerequisite.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `INSTANCE_TYPES` | `t3.large` | Comma-separated EC2 types. The smallest one that fits the largest pending pod (and one of its architectures) is launched. A floor event launches the first one. A value that names no type is refused: the run fails. |
| `SUBNETS` | (none) | Comma-separated subnet ids. The one in the required or preferred zone is used. Unset: the launch template's network settings. |
| `LAUNCH_TEMPLATE` | (none) | Launch template name, or id (`lt-...`): the AMI (any Linux with `curl`), the security group (hosts reach the cluster on port 7400) and the workers' instance profile. |
| `EFS` | (none) | EFS file system id (`fs-...`) for shared volumes. Unset: a shared volume is answered `failed`. |

The handler holds no machine bounds. The minimum and maximum number of workers are the
cluster's `MachineScale`, and the handler reads `room` and `needed` from each event.
`MIN_MACHINES` and `MAX_MACHINES` no longer exist: the handler ignores them if they are set.

The credentials come from the controller's instance profile through IMDS (handler pods are the
only pods that may reach it), or from the usual `AWS_*` variables. The region does not: set
`AWS_DEFAULT_REGION`, or every run fails at its first call to AWS.

## Deploy the responder

Build the candidate from this repository's root. Use a private, digest-pinned image after verifying it in an isolated environment. No image is published: this is reference code to start from.

```sh
docker build -f aws-handler/Dockerfile -t nca-aws-handler:1.2.3 .
```

```python
import json
import os

from nabedra_container_apps import Cluster, Job, MachineScale

subnets = {"eu-west-1a": "subnet-aaa"}                  # one subnet for each zone

aws = Job(
    "aws",
    image=os.environ["NCA_AWS_IMAGE"],                  # the image you built and pushed
    on=["capacity.needed", "machine.idle", "volume.*"],
    infrastructure=True,
    env={
        "AWS_DEFAULT_REGION": "eu-west-1",              # the region of the cluster
        "INSTANCE_TYPES": "t3.large",
        "LAUNCH_TEMPLATE": "nca-worker",
        "SUBNETS": ",".join(subnets.values()),
        "SUBNET_ZONES": json.dumps(subnets),
        # "EFS": "fs-0123456789abcdef0",                # for shared volumes
    },
    reserved_cpu=0.1,
    reserved_memory="128Mi",
    timeout="15m",
)

with Cluster.from_env() as cluster:
    cluster.deploy(MachineScale(min=2, max=20), aws)
```

The responder answers `capacity.needed`, so the cluster needs a `MachineScale`: a deploy of this job without one is refused, and so is removing the `MachineScale` while the job exists. Every subnet in `SUBNETS` needs its zone in `SUBNET_ZONES`, and each zone must match EC2.

Until 1.2.4 the SDK built this job with `aws.infra()`. That function is gone since 1.2.5. A job already deployed with it keeps running: deploy the one above under the same ID, `aws`, to change it. Ready helpers for AWS come with 1.2.6.

Make sure the controllers have an instance profile with the IAM permissions below. Workers must reach the controllers on port 7400 and any EFS mount targets over NFS. Reserve 0.3 core and 384 MiB on each controller for three concurrent event families.

## IAM policy

Attach this to the controllers' instance profile (replace the account, region and the
workers' role):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "Describe",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeInstances",
        "ec2:DescribeInstanceTypes",
        "ec2:DescribeSubnets",
        "ec2:DescribeVolumes",
        "ec2:DescribeVolumesModifications",
        "elasticfilesystem:DescribeAccessPoints"
      ],
      "Resource": "*"
    },
    {
      "Sid": "Launch",
      "Effect": "Allow",
      "Action": ["ec2:RunInstances", "ec2:CreateTags"],
      "Resource": "*"
    },
    {
      "Sid": "PassWorkerRole",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::123456789012:role/nca-worker"
    },
    {
      "Sid": "OnlyOwnInstances",
      "Effect": "Allow",
      "Action": "ec2:TerminateInstances",
      "Resource": "*",
      "Condition": {"StringLike": {"ec2:ResourceTag/nca-cluster": "*"}}
    },
    {
      "Sid": "Volumes",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateVolume",
        "ec2:AttachVolume",
        "ec2:DetachVolume",
        "ec2:ModifyVolume",
        "ec2:DeleteVolume"
      ],
      "Resource": "*"
    },
    {
      "Sid": "SharedVolumes",
      "Effect": "Allow",
      "Action": [
        "elasticfilesystem:CreateAccessPoint",
        "elasticfilesystem:DeleteAccessPoint",
        "elasticfilesystem:TagResource"
      ],
      "Resource": "*"
    }
  ]
}
```

An image declared as `PrivateImage(..., credentials=IAM())` is pulled with the instance role of
each machine that runs it, so that role needs ECR read access (for example the managed policy
`AmazonEC2ContainerRegistryReadOnly`). Workers use the role of the launch template's instance
profile; responder jobs run on controllers and use theirs. The controllers need it in any case:
the controller that takes a deploy resolves the image's tag with its own role.

`ec2:RunInstances` with a launch template also needs `ec2:CreateTags` on the instances it
creates (covered above) and read access to the template (`ec2:DescribeLaunchTemplateVersions`
when the template is given by name in some setups).

## Limits

- A shared volume is the EFS directory `/nca/<cluster>/<volume-id>`, which the hosts mount over plain
  NFS. EFS creates an access point's root directory only on a mount through that access point,
  so create the directory once (or mount the access point once with the EFS mount helper)
  before the first pod uses the volume. `volume.delete` deletes the access point; the files
  under the directory are kept.
- For every `capacity.needed` event the handler subtracts its own launches that have not joined, and that the event's `joining` does not count, from `room`, and for a floor event from `needed` too.
- A host that boots but never joins is not cleaned up by this handler; terminate instances
  tagged `nca-cluster` that are not machines of the cluster from your own tooling.
- The handler has been run against moto, not against live EC2, EBS and EFS. An isolated AWS
  rehearsal is still required before publication.
