# AWS helpers: machines and disks in one line each

**Status: accepted by the owner on 2026-12-24, for 1.2.6, built beside the work on our own ingress.** Records: [docs/testing/1.2.6-aws](../docs/testing/1.2.6-aws/README.md). Written against `release/1.2.6` at `6ca74012f`; find each symbol by name.

A cluster on AWS gets workers and disks without anybody building an image or writing a handler.

## What the owner types

```python
from nabedra_container_apps import Cluster, MachineScale, aws

with Cluster.from_env() as cluster:
    cluster.deploy(
        MachineScale(min=1, max=20),
        aws.Machines("m7i.large"),
        aws.Volumes(),
    )
```

Both return an ordinary `Job` that runs an image we publish. Each can be used without the other.

The instance type is the only thing asked for. It decides what a machine costs, so NCA doesn't guess it. All the rest has a default:

```python
aws.Machines(
    ["m7i.large", "m7i.2xlarge"],     # several: the smallest one that fits the waiting pods
    os="debian:12",
    disk="200Gi",
    subnets=["subnet-a", "subnet-b"],
    security_groups=["sg-1"],
    role="my-workers",
    spot=True,
    start_script="#!/bin/sh\napt-get install -y htop\n",
    tags={"team": "platform"},
)
```

| `aws.Machines(types, ...)` | Default | Notes |
|---|---|---|
| `types` | Required | One type or a list. `t4g`, `m7g` and other ARM types work |
| `os` | `"ubuntu:24.04"` | System and version, written like an image. The newest system image its maker publishes for it, for the processor of the type |
| `ami` | None | Your own system image, instead of `os` |
| `disk` | 50 GiB, or more when a waiting pod needs it | The machine's own disk: images, logs and local volumes. Always encrypted |
| `subnets` | The controller's | Also decides the VPC, because an AWS subnet belongs to one VPC. Several give several zones |
| `security_groups` | The controller's | |
| `role` | None | The instance profile the machine gets, for private ECR images through `aws.IAM()` |
| `spot` | `False` | Cheaper machines that AWS can take back |
| `start_script` | None | A shell script that runs before the machine joins. If it fails, the machine doesn't join |
| `tags` | None | On machines and their disks |
| `launch_template` | None | Name or ID. Everything else AWS lets you choose. A setting given here wins over the template, the template wins over a default |
| `image`, `id` | Ours, `"aws-machines"` | An own copy of the helper's image, for networks without internet. The owner then updates it |

| `aws.Volumes(...)` | Default | Notes |
|---|---|---|
| `efs` | None: a shared volume is refused with that reason | The EFS file system for shared volumes |
| `type`, `iops`, `throughput` | `"gp3"` and what AWS gives with it | For every new disk |
| `kms_key` | The account's own key | Disks are always encrypted |
| `tags`, `image`, `id` | As above, `"aws-volumes"` | |

A **launch template** is AWS's own saved form for starting a machine. An **IAM role** is what AWS lets a machine do.

One step stays outside: the controllers' IAM role needs a policy, because NCA can't give itself rights. We ship one file for each helper, limited to what carries a tag of ours.

`aws.infra()` goes, before 1.2.5 is published. It did both jobs in one and needed an image nobody published. A job already deployed with it keeps running.

## Is it general enough for every cluster?

For every cluster on AWS with one kind of worker, yes. What differs between clusters has a place:

| What differs | Where it lives |
|---|---|
| How many machines | `MachineScale` |
| Which machine, system, disk, network, role, spot | The settings above, then the launch template |
| Telling somebody, writing to another system | A `Webhook` |
| Different rules | Your own handler, for one half or both |

```python
Webhook("ops", url="https://ops.example.com/nca", secret=Secret("ops-key"),
        events=["machine.joined", "machine.left", "capacity.failed"])
```

A webhook hears about a launch. It can't stop one. Somebody who wants to approve each machine writes a handler and keeps our disks. This is why there are two helpers: NCA allows one handler for each event.

**Not covered at first:** two kinds of worker in one cluster, such as some with a GPU. An app whose `requires` asks for a label is told that the helper can't provide it.

## Decisions

### 1. The image

`ghcr.io/nabedra/nca-aws`, public, for amd64 and arm64, one image for both helpers. No new account or secret, next to the code, and no limit for pulls without a login (Docker Hub: 100 in 6 hours for each address, and machines behind one gateway share one).

The SDK sends `"image": {"builtin": "aws"}`. `nca` knows the exact digest that was built with it, so the helper updates with the cluster:

- The release workflow builds and pushes the image first, then builds `nca` with `NCA_AWS_IMAGE` set to `ghcr.io/nabedra/nca-aws@sha256:...`.
- A deploy resolves the word to the digest, as it pins any other image, and the committed job holds both. Applying a log entry never reads the built-in one, because two versions would then disagree.
- When every machine runs the new version, the leader pulls the new image on the controllers and then proposes the new digest. Until that worked, the old one stays. Runs in progress finish on the old one.
- A build without the variable, such as a developer's, refuses the word: `image: this build of nca has no AWS image; pass image=`.

It stays an image and does not become code inside `nca`: about 15 more AWS calls in Rust, nothing here is slow enough to gain from it, and the contract says the cluster itself never creates a machine.

### 2. Settings are environment variables

One variable for each setting, and only for those given. Anybody can read what a job runs with, and the image works without our SDK.

`NCA_AWS_TYPES` (comma-separated), `NCA_AWS_OS`, `NCA_AWS_AMI`, `NCA_AWS_DISK` (`200Gi`), `NCA_AWS_SUBNETS`, `NCA_AWS_SECURITY_GROUPS`, `NCA_AWS_ROLE`, `NCA_AWS_SPOT` (`true`), `NCA_AWS_START_SCRIPT`, `NCA_AWS_LAUNCH_TEMPLATE`, `NCA_AWS_TAGS` (a JSON object); for volumes `NCA_AWS_EFS`, `NCA_AWS_VOLUME_TYPE`, `NCA_AWS_IOPS`, `NCA_AWS_THROUGHPUT`, `NCA_AWS_KMS_KEY`, `NCA_AWS_TAGS`.

The defaults live in the image, not in the SDK. A `NCA_AWS_...` name the image doesn't know is an error that names it, because a newer SDK can meet an older image and a setting must not be ignored in silence.

The commands are `nca-aws machines` and `nca-aws volumes`.

### 3. Rights, region and place come from `nca`

A new field of an infrastructure job, `"aws_role": true` (`Job(aws_role=True)`, so custom handlers have it too). At the start of a run, the controller adds to its environment:

| Variable | Value |
|---|---|
| `AWS_REGION`, `AWS_DEFAULT_REGION` | The controller's region |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | The short-lived keys of the controller's role, as `nca` reads them for ECR |
| `NCA_INSTANCE_ID` | The controller's own instance |

A variable the job sets itself wins. The keys are added when the container is made and appear in no state, log, event or answer. A controller without a role, or not on EC2, starts the run without them, and the helper says so as the reason of the failure. Without this, a machine that allows one hop to its metadata service (AWS's default) gives the helper no keys.

The helper reads the controller's subnet and security groups from AWS with `NCA_INSTANCE_ID`.

### 4. `capacity.failed`

Volumes can say why they failed. Machines can't, and a launch that AWS refuses is tried again for ever without anybody hearing of it. So:

```
POST /v3/shortages/{shortage_id}:failed    {"message": "AWS allows 32 vCPUs in this account and they are in use"}
```

```python
cluster.machines.failed(shortage_id, "...")
```

- Infrastructure and admin keys. A shortage that is closed or unknown answers `404`. The message has 1 to 1,000 characters. The same message again changes nothing.
- The reason appears on the pods that wait, in `cluster.machine_scale.get().problem` (the newest one, or `None`), and as one `capacity.failed` event for each new message of a shortage: `shortage_id`, `message`, `reason`, `pending_pods`, `requires`, `required_zone`.
- It goes when the shortage closes or a machine joins that wasn't there when it was written.
- The cluster still asks again every 10 minutes. The helper exits with 0 after it has said why, so a refusal isn't retried in a tight loop. Only what may work in a moment (throttling, a server error, no connection) ends with an error and is retried.

### 5. A machine that never joins costs nothing for long

Runs of one kind go one after another, so a run must not wait for its machine to join: ten more pods would wait with it.

- The start script reports each step and a failure in one line, `nca-aws: ...`, on the machine's console. It never prints the join token.
- If a step fails, or the machine hasn't joined 8 minutes after it started, it turns itself off, and AWS deletes it (`InstanceInitiatedShutdownBehavior=terminate`). This needs no rights on the machine and no controller.
- At the next event the helper reads the console of the machines of that shortage that ended, and reports the line as the reason. Invites live 10 minutes, so a dead machine doesn't hold a place under the maximum for longer.

### 6. No useless machines

- A type fits when its CPU, memory and disk fit the largest waiting pod. For a type that has run in this cluster, what the joined machine measured counts instead of the estimate.
- If a machine started for a shortage has joined, is empty and the pod still waits, that type isn't started again for the same pod. The next larger one is, or the reason is reported.
- When AWS has no machine of a type left, the next type that fits is tried, then the next subnet.
- A pod that no listed type can hold is reported at once, with the pod's need and the types: `no type in ["m7i.large"] has 16 GiB of memory for a pod; add a larger type to aws.Machines`.

### 7. Machines that AWS takes away

A worker whose instance is gone stays in the cluster as unreachable and counts against the maximum, so a cluster on spot machines would fill up with dead ones. `aws.Machines()` also listens to `machine.lost`. If AWS says the instance has ended, it removes the machine. If the instance still runs, it leaves it alone.

### 8. Systems

`ubuntu:22.04`, `ubuntu:24.04`, `ubuntu:26.04`, `debian:12`, `debian:13` and `amazon-linux:2023`, each only if a machine with it joins on real AWS. The name alone means the newest version we list. Images are found through `ec2:DescribeImages` by the maker's account and name, never by name alone. The start script installs Docker from the system's own packages if it is missing.

### 9. Shared volumes

The folder of a shared volume doesn't exist in EFS until something makes it. The daemon makes it when the mount says it is missing: it mounts the nearest parent that exists, makes the folder with mode 0777 and mounts again.

### 10. Older daemons

New fields of a job, the new command and the new columns wait for `state::SINCE_126` like the rest of 1.2.6. Clusters that don't use the helpers see no difference.

## What has to be fixed on the way

The logic exists twice: `aws-handler/` here, and a newer pair of handlers in our infrastructure repository that fixes the first two rows. The newer pair is the start.

| Today | Effect on a real cluster | Fixed by |
|---|---|---|
| Every disk is attached as `/dev/sdf` | The second disk on a machine is refused for good | The next free name. Not only the 11 that AWS recommends, which would cap a machine at 11 disks |
| No AWS region is set | The handler stops at once | Decision 3 |
| The handler reads its keys two hops away | On AWS's default it finds none | Decision 3 |
| Disk size is not looked at | Launches up to the maximum for a pod that never fits | Decision 6 |
| CPU and memory of a new machine are estimated | The same loop when the estimate is too high | Decision 6 |
| AWS has no machine of that type left | The same request, again and again | Decision 6 |
| A machine that starts but never joins | It costs money until somebody finds it | Decision 5 |
| The start script expects Docker | A plain Ubuntu never joins | Decision 8 |
| The template's own start script is replaced | Monitoring agents and the like are missing | It runs first, then ours |
| A shared volume's folder doesn't exist | The first pod never mounts it | Decision 9 |
| AWS refuses a launch | Tried again for ever, and nobody hears of it | Decision 4 |
| AWS ends a machine | It counts against the maximum for ever | Decision 7 |

## What changes where

| Part | Change |
|---|---|
| `aws-handler/` | One image, two commands, from the newer pair. The two IAM policy files. Everything above that is the helper's |
| `sdk/python/` | `aws.Machines`, `aws.Volumes`, `Job(aws_role=)`, `machines.failed`, `machine_scale.get().problem`; `aws.infra` goes |
| `daemon/` | The built-in image and its move after an update, `aws_role`, `capacity.failed`, the shared folder |
| `release.yml` | Builds, pushes and checks the image before the binaries |
| `scripts/aws/` | Checks may start small machines and use EFS |
| Docs | The API contract, `docs/product/`, the handler's README |

## Use cases

| | |
|---|---|
| Before | I set a minimum and a maximum number of machines. The cluster asks for more when apps don't fit and gives idle ones back. My own job or webhook starts and stops them. |
| After | I set a minimum and a maximum number of machines. More start when apps don't fit and idle ones are given back. On AWS that is one line. Elsewhere my own job or webhook does it. |
| Why | On AWS nobody should have to write or build anything. |

| | |
|---|---|
| Before | My app's files survive restarts and updates. An external disk follows the app to another machine. |
| After | My app's files survive restarts and updates. An external disk follows the app to another machine. On AWS NCA makes the disk. |
| Why | The same. |

Both are 🟡 today because AWS was only simulated. The records run on real AWS, so they can turn 🟢. In journey 4, "That the cluster is at its maximum" becomes "That the cluster is at its maximum, or why AWS refused".

## Left out on purpose

- Other clouds. The names say `aws`, so another one gets its own module.
- A separate `vpc=`. The subnets decide it, and two settings could contradict each other.
- An SSH key and a public address. A launch template has both.
- Creating the EFS file system. It is made once, and deleting it by mistake would delete every app's files.
- Moving pods in the two minutes before AWS takes a spot machine. They start again on other machines, as when any machine dies.
- AWS Auto Scaling groups. They decide by themselves how many machines exist and would fight the cluster.
- Our own AWS installer. It can use the helpers later, and its copies of the handlers can go then.
