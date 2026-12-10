# AWS handler

The reference handler for running Nabedra Container Apps on AWS. Deployed as the handlers of
an app, it turns cluster events into AWS calls:

| Event | What it does | Answer |
|---|---|---|
| `capacity.needed` | Launches EC2 instances with a `machines.invite()` bootstrap as user data; they join as workers. | (the joins) |
| `machine.idle` | Drains the machine, terminates its instance, removes the machine. | (the removal) |
| `volume.create` | Persistent: creates a gp3 EBS volume in the slot's zone and attaches it. Shared: creates an EFS access point for `/nca/<app>/<volume>`. | `volumes.ready()` |
| `volume.attach` | Attaches the EBS volume to the instance. | `volumes.ready()` |
| `volume.detach` | Detaches it (forced when the event says `force`). | `volumes.detached()` |
| `volume.resize` | Grows the EBS volume and waits until AWS reports the new size. | `volumes.resized()` |
| `volume.delete` | Detaches and deletes the EBS volume, or deletes the access point. | `volumes.deleted()` |

A request AWS refuses for good (quota, bad zone, unsupported size) is answered with
`volumes.failed()`; anything else makes the run exit non-zero and the cluster runs it again.

## Idempotency

The cluster delivers every event at least once, and `volume.*` and `capacity.needed` are
emitted again while they are unanswered. Every step is safe to repeat:

- Instances carry the tags `nca-cluster` and `nca-event` and are looked up before launching;
  `run_instances` also carries `ClientToken=nca-<cluster>-<event>`.
- EBS volumes and access points carry `nca-cluster` and `nca-volume` (the cluster's volume id)
  and are looked up before creating; `create_volume` and `create_access_point` also carry a
  client token.
- Attach, detach and delete look at the current state first; "already gone" counts as done.
- `machine.idle` only touches instances tagged with this cluster's id, so it never terminates
  a host it did not launch (controllers, hosts you added by hand).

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

## Deploy it as a handler-only app

Build the image from the repository root and push it where the cluster can pull it:

```sh
docker build -f aws-handler/Dockerfile -t ghcr.io/acme/nca-aws-handler:1.1.0 .
docker push ghcr.io/acme/nca-aws-handler:1.1.0
```

Then declare an app that has only handlers:

```python
import os
from nabedra_container_apps import App, Cluster, Handler, PodSpec

spec = PodSpec(
    image="ghcr.io/acme/nca-aws-handler:1.1.0",
    cpu=0.1,
    memory="128Mi",
    env={
        "MIN_MACHINES": "2",
        "MAX_MACHINES": "20",
        "INSTANCE_TYPES": "t3.large,m6i.xlarge,m6i.2xlarge",
        "SUBNETS": "subnet-aaa,subnet-bbb,subnet-ccc",
        "LAUNCH_TEMPLATE": "nca-worker",
        "EFS": "fs-0123456789abcdef0",
    },
)
with Cluster("https://cluster.example.com", api_key=os.environ["NCA_API_KEY"]) as cluster:
    cluster.deploy(App("aws", handlers=[
        Handler("capacity.needed", pod_spec=spec, timeout="10m"),
        Handler("machine.idle", pod_spec=spec, timeout="15m"),   # drains wait up to 10 minutes
        Handler("volume.*", pod_spec=spec, timeout="15m"),
    ]))
```

Each run gets its own short-lived API key (`infrastructure` scope for these events), so the app
needs no key or secret of its own. Runs go on controllers, so the controllers' instance profile
is what the handler acts as.

IMDSv2 from a container needs one more network hop: give the controllers' instances
`HttpPutResponseHopLimit` 2 (`aws ec2 modify-instance-metadata-options --instance-id ...
--http-put-response-hop-limit 2`), or set it in their launch template.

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

- A shared volume is the EFS directory `/nca/<app>/<volume>`, which the hosts mount over plain
  NFS. EFS creates an access point's root directory only on a mount through that access point,
  so create the directory once (or mount the access point once with the EFS mount helper)
  before the first pod uses the volume. `volume.delete` deletes the access point; the files
  under the directory are kept.
- `capacity.needed` launches nothing while machines are still joining (`joining > 0`); it is
  asked again when they join or when their tokens expire.
- A host that boots but never joins is not cleaned up by this handler; terminate instances
  tagged `nca-cluster` that are not machines of the cluster from your own tooling.
- Verified against moto (a local fake of the EC2 and EFS APIs) only, never against an AWS
  account.
