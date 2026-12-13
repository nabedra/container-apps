# AWS handler

The reference handler for running Nabedra Container Apps on AWS. Deployed as an infrastructure job, it turns cluster events into AWS calls:

| Event | What it does | Answer |
|---|---|---|
| `capacity.needed` | Launches EC2 instances with a `machines.invite()` bootstrap as user data; they join as workers. | (the joins) |
| `machine.idle` | Drains the machine, terminates its instance, removes the machine. | (the removal) |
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
- Idle removal checks the cluster and shortage tags and the minimum worker count
  before terminating an instance.

The local provider rehearsal uses simulated AWS responses. Live EC2, EBS and EFS
convergence remains a release prerequisite.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MIN_MACHINES` | `0` | `machine.idle` keeps the machine when the cluster has this many workers or fewer. |
| `MAX_MACHINES` | `10` | `capacity.needed` never takes the worker count above this. |
| `INSTANCE_TYPES` | `t3.large` | Comma-separated EC2 types. The smallest one that fits the largest pending pod (and one of its architectures) is launched. |
| `SUBNETS` | (none) | Comma-separated subnet ids. The one in the required or preferred zone is used. Unset: the launch template's network settings. |
| `LAUNCH_TEMPLATE` | (none) | Launch template name, or id (`lt-...`): the AMI (any Linux with `curl`), the security group (hosts reach the cluster on port 7400) and the workers' instance profile. |
| `EFS` | (none) | EFS file system id (`fs-...`) for shared volumes. Unset: a shared volume is answered `failed`. |

The AWS region and credentials come from the controller's instance profile through IMDS
(handler pods are the only pods that may reach it), or from the usual `AWS_*` variables.

## Deploy the responder

Build the candidate from this repository's root. Use a private, digest-pinned image after verifying it in an isolated environment. The factory has no published default image.

```sh
docker build -f aws-handler/Dockerfile -t nca-aws-handler:1.2.0 .
```

```python
import os
from nabedra_container_apps import Cluster, aws

with Cluster.from_env() as cluster:
    cluster.deploy(aws.infra(
        image=os.environ["NCA_AWS_IMAGE"],
        launch_template="nca-worker",
        subnets={"eu-west-1a": "subnet-aaa"},
        max_machines=20,
    ))
```

The factory sets `SUBNET_ZONES` as sorted JSON. Each configured zone must match EC2. Make sure the controllers have an AWS region, provider credentials and the IAM permissions below. Workers must reach the controllers on port 7400 and any EFS mount targets over NFS. Reserve 0.3 core and 384 MiB on each controller for three concurrent event families.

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

`ec2:RunInstances` with a launch template also needs `ec2:CreateTags` on the instances it
creates (covered above) and read access to the template (`ec2:DescribeLaunchTemplateVersions`
when the template is given by name in some setups).

## Limits

- A shared volume is the EFS directory `/nca/<cluster>/<volume-id>`, which the hosts mount over plain
  NFS. EFS creates an access point's root directory only on a mount through that access point,
  so create the directory once (or mount the access point once with the EFS mount helper)
  before the first pod uses the volume. `volume.delete` deletes the access point; the files
  under the directory are kept.
- `capacity.needed` subtracts pending joins from the shortage and the machine bound.
- A host that boots but never joins is not cleaned up by this handler; terminate instances
  tagged `nca-cluster` that are not machines of the cluster from your own tooling.
- The 1.2.0 candidate still requires an isolated EC2, EBS and EFS rehearsal before publication.
