# Machines and disks on AWS

```python
from nabedra_container_apps import Cluster, MachineScale, aws
with Cluster.from_env() as cluster:
    cluster.deploy(MachineScale(min=1, max=20), aws.Machines("m7i.large"), aws.Volumes())
```

With NCA 1.2.6 or later, this keeps between one and twenty workers and gives apps encrypted
Amazon EBS disks on demand. Pick the instance type you want to pay for. You can use either
helper on its own. Each runs as a job on a controller when the cluster needs it.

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

## Settings for both jobs

* `tags={"team": "platform"}` (`NCA_AWS_TAGS`, a JSON object) adds your tags to new resources.
* `id` names the job. The defaults are `aws-machines` and `aws-volumes`.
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

Keep the other helper in the deploy. Replace the one you want to change with an infrastructure
`Job` and give it `aws_role=True` if it needs the controllers' credentials. Only one handler can
own an event. The machine events are `capacity.needed`, `machine.idle` and `machine.lost`.
The disk events are `volume.create`, `volume.attach`, `volume.detach`, `volume.resize` and
`volume.delete`. See the [event and response contract](../docs/api/v3.md).
