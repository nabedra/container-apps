# VRLT-010 · Installer is optional and repeatable

**PASS.** Both [Resilient installations](#resilient-installer-follow-up) passed
creation, identical repeats, SDK deployment, HTTPS and removal. The customer
installation also passed scaling with CloudFormation denied and preserved the
existing network. This completes the record alongside the earlier
[Small installation and deletion](#additional-installer-round-attempt-2-of-2),
[manual customer deployment and scaling](#manual-deployment-and-scaling-follow-up)
and [rejection of missing worker groups](#incomplete-input-rejection).
Those completed paths were not repeated.

## Earlier offline evidence

**BLOCKED** · Second round, attempt 1 of 2. Product revision `88a989cb414c17cfd44fa2851b3df089a38d59dc`.
The installer source and templates are unchanged from the first-round product revision `c4f73158385ee12067bfe86e0937749c72eb4a55`.
Offline WSL Ubuntu, Python 3.14 and cfn-lint 1.64.0. No installed daemon binary was exercised.

## Observations

- cfn-lint Small exit 0. Resilient reported W1030 and W1033, warning-only exit 4; they concern the blank defaults for `IngressTargetGroup` and `PrivateSubnets` used in the existing-network branches. The parameter rules exercise below confirmed these branches are unavailable with blank defaults. No lint errors were emitted.
- The generator reproduced the checked-in templates byte for byte: Small 28,445 bytes; Resilient 47,080 bytes. Both export `Endpoint`, `ClusterId` and `Ingress`. Extracted provider and node Python compile; the bundled node matches its source and the preparation shell parses and includes the public verification key.
- Evaluated the actual template assertions for all four Small and all 32 Resilient combinations of supplied and omitted network parameters. Every incomplete selection was rejected, including a selection with the existing VPC and absent required subnet or target group. All-empty selects the new VPC branch; all required inputs present selects the existing-network branch. All VPC, subnet, NAT, EIP, route, routing association and internet gateway resources encountered are guarded by `New`. This is an offline negative control over the actual generated template rules.
- Source inspection found matching setup, join, JSON status and context storage contracts in `daemon/src/cli/{setup.rs,mod.rs}`, `daemon/src/api/admin/{local.rs,info.rs}` and `daemon/src/api/client.rs`. The installer uses a saved context for recovery, requires a matching recorded cluster/machine identity, persists EC2 launch tokens, restricts target deregistration to recorded registrations, and checks for tagged autoscaled instances at teardown. These paths were inspected; their behavior on EC2 and CloudFormation remains unobserved.
- The executable bundled provider preflight fixture failed before invocation because `boto3` was absent from the isolated lint environment. No AWS request was sent. No rerun was performed.

[Raw offline output](assets/VRLT-010/offline.txt)

## Second round, attempt 1

The previously blocked bundled-provider preflight ran once and exited 0 in a separate Linux-filesystem clone of `88a989cb4`, with Python 3.14.4, boto3 1.45.8 and PyYAML 6.0.5. The extracted provider SHA-256 was `62e982123dbe1275c21459137600616128cb723e397523537b59508bbc61816b`. Earlier lint, rendering and parameter checks were not repeated. The fixture's client factory was corrected to accept the provider's `config` keyword, as in the VRLT-008 simulator.

- The bundled Resilient provider accepted exactly the three selected private subnets in three distinct availability zones, the selected cluster and worker security groups, and the existing HTTPS target group on port 443. The mock AWS read calls were verified against those specific selections, including the target group's attributes, NLB and listener.
- Removing one subnet caused the provider to refuse the network with `expected one subnet per distinct zone`. All six mocked client call histories were unchanged from before the refusal, establishing that the negative control made no additional network or other service queries. No write APIs were exposed by the fixture.
- The check used an empty process environment except for the explicit credential-file and metadata disabling settings, and denied socket network operations through a Python audit hook. No AWS request, stack operation, daemon or app deployment was exercised.

[Raw provider preflight output](assets/VRLT-010/round2-provider.txt)

## What remains

The frozen record requires real AWS creation of both layouts, repeat installation with identical identity and resources, SDK app deployment and identity readback, machine topology/counts, teardown, both customer installation variants, app deployment and scaling with CloudFormation denied, and a live negative control proving no substitute network. The runner policy in `scripts/aws/setup.yaml` grants `cloudformation:DescribeStacks` but has no CloudFormation create/delete, IAM provisioning, NAT gateway or NLB management permissions, and cannot create the private network topology. The runner instructions in `.agents/skills/testing/aws.md` prohibit bypassing these permissions and budget controls. No stack creation or deployment was attempted. Provisioning and cleanup require an authorized disposable test account or a runner with the required permission and budget gates.

## Reproduction

Use a separate Linux-filesystem clone of the revision, and copy the check script into its documented location. Create an isolated virtual environment with `cfn-lint==1.64.0` and `boto3` installed. Run each lint command once, accepting warning-only exit 4 for inspection and preserving its output, and execute the Python portion once with AWS configuration and credentials disabled. The Python process prohibits network connections and exposes only mocked AWS read APIs to the bundled provider.

```sh
cfn-lint aws-handler/stacks/small.yaml
cfn-lint aws-handler/stacks/resilient.yaml
# Inspect warning-only exit 4; errors must be recorded.
env -i PATH=/usr/bin:/bin HOME="$PWD" AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true \
    /path/to/venv/bin/python docs/testing/1.2.9/daemon/helpers/VRLT-010/check.py
```

A live run remains required after the permissions are available. One attempt remains.

To reproduce only the completed second-round preflight, use a separate Linux clone at `88a989cb4` and Python with boto3 and PyYAML installed. Copy the updated record check into the clone and run:

```sh
env -i PATH=/usr/bin:/bin HOME="$PWD" AWS_CONFIG_FILE=/dev/null \
    AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_EC2_METADATA_DISABLED=true \
    /path/to/venv/bin/python docs/testing/1.2.9/daemon/helpers/VRLT-010/check.py --provider-only
```


## Second round, attempt 2 (final)

**BLOCKED.** Source revision `1106f75382eabdca05ad5030b2f27c532ca1a4a4`. Separate clean clone on the WSL Ubuntu Linux filesystem, Python 3.11.18, botocore/boto3 1.44.15 and PyYAML 6.0.4. No daemon binary was installed or run.

- Regenerated both checked-in templates with `python aws-handler/stacks/render.py`. Small (28,445 bytes) and Resilient (47,185 bytes) both matched their checked-in bytes exactly. The changed Resilient template SHA-256 is `e61ec8d4253bf5466aef3e86fe101f317b5c3fda9f9f6f5ad63e75ccbe1c3d4c`.
- Parsed the generated Resilient resource graph and found exactly three target groups. ApiTargets uses TCP health checks, and HttpsTargets and HttpTargets use HTTP checks at port 7401, path /ready, expecting status 200. All three explicitly set a timeout of 3 seconds, interval of 5 seconds and healthy and unhealthy thresholds of 2. This confirms the timeout is smaller than the interval in all three resources. Actual health check timing on NLBs remains unobserved.
- The AWS credential fields from the two owner settings files agreed. STS verified the intended IAM user and CloudFormation DescribeStacks verified that the test stack belongs to the same account in us-east-1. With this caller, CloudFormation ValidateTemplate accepted the exact changed Resilient template, which contains 59 resources and 10 parameters. This validates the template body through the service. It does not create resources, exercise their service-level constraints or establish provisioning permissions.
- The earlier runner-policy conclusion was based on a different identity and is superseded. No inference about the intended user's provisioning permissions was made. No IAM request, change set, stack mutation or provisioning request was sent during this attempt.
- The latest recorded live VPC creation in VRLT-006 (evidence commit `11b6ae771619dc574bb4678f757eb768c4bed4e2`) was refused because the account had reached its maximum number of VPCs. The stack rolled back, was deleted, and the cleanup inventory found zero gateways, addresses and disks. No new VPC-capacity check or creation was performed for this attempt. There is also no approved prepared AMI or released signed image for the full installer run.

The full frozen record remains unobserved on real AWS, including both layouts, repeat installation, SDK deployment, topology, cleanup, customer-network installation, customer-managed installation, CloudFormation-denied app deployment and scaling, and the live negative control. The prior offline negative controls remain recorded above. The next live check requires available VPC capacity and an approved prepared AMI or released signed image, together with the authorized budget and cleanup gates. The final permitted attempt has been used.

[Screened final attempt output](assets/VRLT-010/round2-attempt2.txt)

To reproduce the completed checks, use a separate Linux-filesystem clone at the revision above. Record both template hashes, run the renderer once and compare the resulting hashes to the originals. With PyYAML, parse the Resilient template and check the target group properties against the values above. In a separate process, load only the credential and region fields from the two documented settings files, require their agreement and verify STS caller and the nca-test stack account and region. With boto3/botocore, call CloudFormation ValidateTemplate with TemplateBody equal to the exact regenerated Resilient file and retain only the resource/parameter count. No stack or IAM operations are needed for this limited check.
## Remaining rollout checks, attempt 1 of 2

**PARTIAL_PASS.** Live AWS, us-east-1, candidate and check revision
`099dfa456b068f256228f7d17469fe3ec347a5a3` (product tree from `3aff34fd6`).
Binary SHA-256 `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`.

The authorized local runner verified its caller, test account and region, reserved a maximum of
$5.18, confirmed unused private subnet CIDRs in the existing test VPC and created a dedicated
customer-network fixture with automatic rollback. Seven on-demand Ubuntu 24.04 m7i.xlarge EC2
hosts were allocated for at most 45 minutes. The deployment client was on the existing public
test subnet; three controllers and three ingress workers were on three distinct private subnets.
Both load balancers were internal and belonged to the fixture. No new VPC was created.

- All seven actual EC2 instances were in the selected VPC, subnet and isolated security group.
  The six cluster hosts had no public IPv4. All six installed candidate binaries matched the
  binary hash and pulled the same pinned BusyBox workload image by its real digest
  `sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662`.
- The documented CLI setup and join sequence formed a real cluster. Its three controllers agreed
  on the same three voters and available quorum. NCA reported three baseline ingress workers in
  three zones, matching EC2 IDs and zone metadata. MachineScale reported three workers with max
  three, demonstrating that controllers were excluded in this manual cluster.
- The separate SDK host's own EC2 role session matched its instance and received an explicit
  authorization denial for CloudFormation DescribeStacks. The check stopped before SDK app
  deployment, at a fixture error issuing a deploy-scoped key for an app that did not yet exist.
  The daemon's `deployment_grants` contract requires an existing workload. That scoped key also
  cannot change scale. The app-deployment and scaling scenario needs the NCA administrator key
  on this same CloudFormation-denied EC2 SDK host. No product defect was established.
- The incomplete-input control submitted the exact shipping Resilient template with the existing
  VPC, all three selected private subnets and the actual existing target group, omitting only
  WorkerGroups. The CloudFormation create change set reached CREATE_COMPLETE. It was never
  executed, and the review-only stack reached DELETE_COMPLETE. The whole VPC, subnet, route
  table and security group inventory was exactly unchanged. This establishes that the preview
  made no substitute network, but the live omission rejection remains unobserved. The next
  control must submit CreateStack and recognize the exact CompleteNetwork assertion, using a
  guarded, nonbillable resource section where necessary.
- The runner ended with exit 1. It terminated all seven instances, deleted the fixture and
  verified zero remaining NAT gateways, reserved addresses, disks, both load balancers and
  both target groups, private subnets, route tables, security groups and interfaces. An
  independent read-only inventory confirmed both the fixture stack and review stack
  DELETE_COMPLETE and zero active hosts or remaining tagged billable resources.

The full Small and Resilient installer launches, identical-input repeats, SDK app launches,
optional installer on existing customer infrastructure and the live omission rejection remain
unobserved. This attempt exercised manual provisioning independently of the bundled installer.
One final authorized attempt remains. A full installer run still needs a matching clean prepared
AMI or signed release, with independent lifetime and deletion safeguards for the AMI, snapshots
and both stack layouts. No released candidate or test AMI was created in this attempt.

[Screened live results and independent cleanup](assets/VRLT-010/remaining-attempt1.json).

To reproduce the completed attempt from the pushed, clean test revision with verified local
runner credentials in the documented account and region:

```sh
scripts/aws/check run VRLT-010 \
  --ref 099dfa456b068f256228f7d17469fe3ec347a5a3 \
  --network 099dfa456b068f256228f7d17469fe3ec347a5a3
```

This command is a historical reproduction, and the remaining attempt must first correct the
fixture authority and incomplete-input procedure.

## Remaining rollout checks, attempt 2 of 2 (final)

**PARTIAL_PASS.** Live AWS, us-east-1, candidate and check revision
`15794a801ee0885328cb2e38da32ee4cf6df17d5` (unchanged product tree from `3aff34fd6`).
Binary SHA-256 `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`.

The local runner verified its caller, test account and region, confirmed unused fixture subnets,
and reserved at most $5.18 before creating a bounded customer network inside the existing test VPC.
It again allocated seven on-demand Ubuntu 24.04 m7i.xlarge EC2 hosts for at most 45 minutes.
The check ran once. The combined manual deployment check exited 1 after the observations below.

### Incomplete-input rejection

This time the check called CloudFormation CreateStack with the exact Parameters, Rules and
Conditions from the checked-in Resilient installer. It selected a real existing VPC, the three
actual private subnets and the actual existing target group, leaving the required WorkerGroups
parameter omitted. To make unexpected rule acceptance harmless, the submitted template's
resource section consisted solely of a nonbillable, never-signaled 30-second wait condition and
its handle. Creation allowed only those two resource types, with a two-minute stack timeout
and rollback. It could not create installer IAM resources, EC2 hosts or a network.

CloudFormation recorded the production CompleteNetwork assertion rejection before any guard
resource began creation, and the negative stack reached ROLLBACK_COMPLETE. The check deleted
that stack and verified exactly unchanged VPC, subnet, route table and security group
inventories. Thus the actual production parameter rule rejected the incomplete selection in a
real CreateStack operation, before any resource could be created. The negative control
exercised the validation rule with the guarded resource section, while a full installer stack
and its provisioning provider remained unexercised.

### Manual customer installation and SDK deployment

- All six candidate cluster hosts had only private addresses, in the chosen three private
  subnets, in the selected VPC and isolated security group. The separately provisioned SDK
  client occupied the existing public test subnet. All EC2 identities, subnets, groups and
  zones matched the runner allocation. No new VPC was created.
- The six installed binaries matched the candidate hash and all six hosts pulled the same
  pinned workload image by its real digest
  `sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662`.
  Documented CLI setup and joins produced three agreeing voters and three baseline ingress
  workers in three actual zones. MachineScale reported workers=3 and max=3, with controllers
  excluded from the count. All three proxies returned private readiness before registration.
- The local runner registered only the six known hosts in the customer's two existing target
  groups. The actual AWS health responses showed exactly three healthy controllers in the
  API group and three healthy workers in the application group. The SDK connected through the
  selected private controller NLB DNS endpoint, read the matching cluster ID and saw
  three voters and six machines.
- The SDK client machine used its own EC2 role. Its STS session matched that actual instance
  and a CloudFormation DescribeStacks call received explicit authorization denial. From the
  same client with its NCA administrator key, the SDK submitted the pinned application
  declaration at scale 1. The deployment returned `ready` and the app status reported
  desired=1, ready=1, running=1. The separately attempted combined assertion about
  the subsequently listed pods' count, worker-only placement and image digest failed.
  The fixture did not persist its individual pod fields, so which predicate failed remains
  unobserved. It did not reach the HTTPS application probe, scale to 3 or the second
  CloudFormation denial probe.
- The source confirms that the image pinning path preserves a supplied SHA-256 digest
  (`daemon/src/scheduler/digest.rs`) and that the pod readback reconstructs its
  repository and digest (`daemon/src/state/rollout.rs`). The app status and pod DTO use
  active, ready and reachable allocation state, but were separate live reads. The manual
  fixture used MachineScale without a zone policy, under which controllers remain
  eligible for placement (`daemon/src/state/zones.rs`). Worker-only placement is
  therefore an unsupported fixture assumption for that manual cluster, and a plausible
  explanation for the compound assertion. No individual failed predicate was established
  from the retained data and no product failure is inferred.

### Cleanup and verdict

The test exited 1 and the local runner terminated all seven instances. Both the customer
fixture and the negative control reached DELETE_COMPLETE. The runner verified zero test
NAT gateways, addresses, disks, load balancers, target groups, private subnets, route tables,
security groups and interfaces. Independent read-only inventory confirmed both stacks deleted
and zero active hosts or remaining tagged billable resources.

The latest evidence covers manual CLI provisioning, a customer-owned network with real private
hosts and both healthy NLB target groups, controller endpoint/cluster identity readback,
an actual SDK app deployment reaching one ready replica from a CloudFormation-denied EC2
client, and the live incomplete-input assertion rejection. It does not establish the manual
scale operation or application traffic through the selected NLB. The complete Small and
Resilient installer launches, identical-input installer repetitions and optional installer
installation on a pre-existing customer network remain unobserved. The available account had
no matching clean prepared AMI or signed release, and the available runner did not establish
independent expiry and cleanup for a newly registered AMI, its snapshots and completed
installer stacks. No such AMI, snapshot or installer stacks were created. Both authorized
attempts are exhausted. The rubric remains PARTIAL_PASS.

[Screened final live observations and independent cleanup](assets/VRLT-010/remaining-attempt2.json).

Historical reproduction from the clean pushed check revision, with the verified local runner
account and region:

```sh
scripts/aws/check run VRLT-010 \
  --ref 15794a801ee0885328cb2e38da32ee4cf6df17d5 \
  --network 15794a801ee0885328cb2e38da32ee4cf6df17d5
```

This command records the final authorized attempt. A later authorized verification must
observe the individual pod predicates, deploy and scale the manual app with its actual
placement policy, exercise application traffic, and complete both actual installer layouts
and the existing-network installer using a matching, independently time-bounded image and
stack fixture.

## Manual deployment and scaling follow-up

**PARTIAL_PASS.** One authorized AWS run at `e156afaaf9e799a3b1d5d19ad8264f1944bc773a`
in us-east-1. All 23 manual observations passed in 153 seconds. The record still requires
Small and Resilient installer launches, identical-input repeats with stable IDs and no duplicates,
SDK deployment, layout and teardown checks for each, and a separate optional installer run on
an existing customer network with a denied app client. No attempt remains in this round.

- The verified local runner reserved at most $5.18 under the unchanged $100 limit with $80.10
  booked at dispatch. The fixture used seven Ubuntu 24.04 `m7i.xlarge` hosts with a 45-minute
  lifetime. The separate SDK client used an existing public subnet. All three controllers and
  three ingress workers had private addresses only in the selected subnets across three zones.
  The six installed binaries matched SHA-256
  `00b3dc7af9b0b39e0d60c14136837ceddf4f016c4cdc385c42fa7bbdf95371f7`.
- The customer fixture was provisioned by the local runner. NCA used manual CLI setup and
  joins. AWS reported three healthy targets on each selected network load balancer (NLB).
  The SDK read the matching endpoint, cluster ID, six machines and three voters through the
  private API NLB. Before deployment and after scaling, STS matched the EC2 client role session
  to that host and CloudFormation denied its `DescribeStacks` request.
- The SDK deployed the pinned BusyBox app and then deployed `app.replace(scale=3)`. The stored
  declarations matched the requested scales, port 8080, image and HTTPS route. Desired, ready
  and running counts were 1/1/1, then 3/3/3, with zero pending both times. All ready pods
  matched the app and digest `sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662`.
  The cluster ID stayed the same.
- The SDK read a fixed three-worker fleet and no zone policy. In this configuration
  [placement permits controllers](../../../../../../daemon/src/state/zones.rs). The one pod
  ran on a controller. At three replicas there was one on each controller. This demonstrates
  why a worker-only assertion is invalid here. The exact cause of the earlier failure remains
  unknown. This manual result gives no evidence for the installer's configured zone policy.
- At each scale the SDK host opened a new socket to the selected application NLB on port 443,
  verified the certificate chain and hostname for `vrlt010.test`, and received TLS 1.3,
  HTTP 200 and body `vrlt010` on its first request.
- The runner removed all seven hosts, recorded `DELETE_COMPLETE` and found no owned resources.
  Independent inventory confirmed deletion and zero remaining tagged machines, volumes,
  interfaces, gateways, addresses, private subnets, route tables and groups. Both NLBs and both
  target groups were gone. The monthly ledger stood at $85.28 at cleanup.

[Screened manual observations, runner and cleanup](assets/VRLT-010/manual-scaling.json).
The [previous live rejection](#incomplete-input-rejection) still applies. The installer, daemon
and SDK sources are unchanged from that run. This focused attempt skipped the independent
negative control.

### Installer readiness

The region had four VPCs, no allocated elastic IP addresses and one account-owned machine image.
That private x86-64 image had a 32 GiB root volume. Its metadata did not establish a clean,
matching 1.2.9 build and AWS helper digest. The manual runner's rollback timer cannot verify a
completed installer or clean up a prepared image and its snapshots. No new image, snapshot,
installer stack or IAM grant was requested.

The verified local runner was denied `iam:SimulatePrincipalPolicy`, `iam:ListUserPolicies`,
`iam:ListAttachedUserPolicies` and `iam:ListGroupsForUser`. These are diagnostic actions.
No missing installer provisioning permission was established. The standard vCPU quota lookup
also returned `AccessDeniedException`. All seven requested machines launched.
The [full installer checklist](../../helpers/VRLT-010/INSTALLER.md) separates the remaining
permissions by caller, image verification, independent expiry and cleanup, and observations
required before a PASS.

### Reproduce the manual phase

Use a clean Linux clone at the revision above and verify the intended local caller, account,
region and runner limits before dispatch. The standard invocation without the environment
switch includes the original negative control.

```sh
sha=e156afaaf9e799a3b1d5d19ad8264f1944bc773a
NCA_VRLT010_MANUAL_ONLY=1 scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha"
```

## Complete installer, attempt 1 of 2

**BLOCKED** for the installer portion. The record remains **PARTIAL_PASS**. On the first
authorized run of this round, the verified local runner in us-east-1 dispatched revision
`bcf10af00cb488272a38bbe85a65933ac4c9cc09` once from an isolated WSL checkout.
The 1.2.9 bundle matched the source trees and embedded AWS handler digest. The local binary
SHA-256 was `a07c1efb34818ae0371bb5edfaae6f91fb4625b65605c4ddf22680824afdca65`.
No machine booted that binary.

The full reservation would have been $14.00. The runner booked only the $0.15 cleanup
preflight, bringing the month's ledger to $83.79. CloudFormation, acting for the verified
runner, received `AccessDenied` on `secretsmanager:CreateSecret` for the empty preflight
administrator secret. The service reported no identity policy granting that action. The
requested name was `Admin-` followed by 12 alphanumeric characters, without the stack name.
No secret value was supplied. No other explicit denial appeared in the stack events.

The temporary cleanup role had a physical ID when creation was canceled. It never reached
`CREATE_COMPLETE`. CloudFormation reported the role deleted, then the parent reached
`ROLLBACK_COMPLETE` and `DELETE_COMPLETE`. The runner exited 1 after 171 seconds.
A separate read found the stack absent and zero matching hosts, images, snapshots, disks,
interfaces, network resources or S3 objects. The cleanup function, image preparation,
Small, Resilient and customer installer stacks and all three SDK clients never started.

[Screened runner, guard events and final inventory](assets/VRLT-010/full-attempt1.json)

The next attempt needs permission for the disposable secret under the actual generated name.
The client must bind the secret to the installer resource ID even if the name lacks the
stack prefix. The remaining installer lifecycle permissions, successful installation,
identity and resource stability on repeat, topology, SDK activity, customer network selection
and teardown are still unobserved. The manual and negative controls were not repeated.

Historical invocation with the matching private bundle in `NCA_INSTALLER_IMAGE_BUNDLE` and
the verified test credentials and region in the runner environment.

```sh
sha=bcf10af00cb488272a38bbe85a65933ac4c9cc09
scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha" --full-installer
```

## Complete installer, attempt 2 of 2

**PARTIAL_PASS.** The installer portion was **BLOCKED** during image preparation. The
[manual deployment and scaling](#manual-deployment-and-scaling-follow-up) and the
[live omission rejection](#incomplete-input-rejection) still apply. The last authorized
attempt ran once at `1c164891f8639b912a0698e23fb21c70daeba5a8` in a clean WSL Ubuntu
clone, with the same product trees and private bundle as attempt 1.

### AWS preflight and preparation

- The two local settings files agreed. STS verified the intended IAM user and the
  `nca-test` stack verified the account in us-east-1. The $14.00 worst case fit the
  $100 monthly cap. Only $0.15 for expiry and $0.50 for image preparation were booked,
  bringing the month's ledger to $84.44.
- The empty administrator secret, cleanup role, instance profile, named Lambda and
  independent expiry resource all reached `CREATE_COMPLETE`. The timer was armed.
  No local process read a secret value. The installer child and SDK role never ran,
  so the check did not establish the permissions of those callers.
- The first `t3.medium` started at 21:06:09 UTC and began terminating at 21:08:28.
  It prepared a fresh Ubuntu 24.04 disk offline. AWS completed the encrypted snapshot,
  registered the private image and reported no additional image launch or snapshot
  creation permissions. The runner's dry runs for deregistration and snapshot deletion
  succeeded.
- A separate `t3.medium` started at 21:16:41 UTC and began terminating at 21:18:52.
  The first boot passed the clean-state and machine identity checks, binary SHA-256
  `a07c1efb34818ae0371bb5edfaae6f91fb4625b65605c4ddf22680824afdca65`, version
  1.2.9, embedded helper reference, Python, modules, SSM agent, registry service and
  `docker info` checks. The live console then emitted `NCA-IMAGE-FAILED-31`.
  [Probe line 31](../../helpers/VRLT-010/image/probe.sh#L31) ran the following command
  after the runner substituted the exact reference from the bundle.

```sh
docker pull '127.0.0.1:39101/nca-aws@sha256:1f45eaf991a4fb16374af569f967d48d94fc229cfbaa2506b17d41ceffe7c0e5'
```

The digest matched the OCI image manifest and the reference embedded in the binary.
The probe redirects Docker's output to `/dev/null`. The registry suppresses request
logs. The failure marker establishes which command failed. It does not identify why.
The subsequent local digest inspection and the probe's success marker were never reached.

### Cleanup and remaining work

**Cleanup pending at 21:57:39 UTC on 2026-12-26.** Both hosts terminated. The
runner and its independent Lambda waited for one detached builder disk which
AWS still reported as `deleting`. CloudFormation began deleting the expiry resource
at 21:24:03. At 21:38:38 it returned `cleanup verification failed` and the stack
reached `DELETE_FAILED`. The final runner error was `stack removal failed` and the
check exited 1 after 2,141 seconds. This cleanup error masked the earlier Docker
failure in the runner summary. No permission denial was observed.

The verified runner then used only the scoped [image cleanup helper](https://github.com/nabedra/container-apps/blob/e9b46e0307f99f78b8673e416659907fe36e8748/docs/testing/1.2.9/daemon/helpers/VRLT-010/image/cleanup.py)
from `e9b46e030` for this run. It checked the ownership tags, private image and
snapshot, absence of consumers and interfaces, and the detached disk's deletion
state before removing the image, snapshot and bundle. Independent inventory
confirmed zero active machines, images, snapshots, objects, interfaces and network
resources. The empty secret and instance profile reached `DELETE_COMPLETE`.
One detached 20 GiB builder disk was still deleting. Final deletion of the expiry
stack, its function and role remained to be verified after the disk cleared.

No Small, Resilient or existing-network installer was started. Their launches,
identical-input repeats, topology, endpoint and cluster ID readback, SDK deployment,
customer scaling and teardown remain unobserved. Neither the manual check nor the
negative control was repeated. No attempt remains in this round. A future authorized
check should preserve a screened Docker pull error on the isolated first boot before
trying the installers again.

[Screened runner, first-boot marker and independent inventory](assets/VRLT-010/full-attempt2.json)

Historical invocation with the private bundle in `NCA_INSTALLER_IMAGE_BUNDLE` and
the verified test credentials and region in the runner process.

```sh
sha=1c164891f8639b912a0698e23fb21c70daeba5a8
scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha" --full-installer
```

### Cleanup confirmed on 2026-12-26 at 22:45:30 UTC

For `1c164891f`, the detached builder disk cleared and the scoped cleanup helper
reported no remaining image resources. One ordinary cleanup-only deletion of
the original parent finished. All seven entries, including `Expiry`, `Guard` and
`GuardRole`, reached `DELETE_COMPLETE`. The parent was absent by name. The
[screened follow-up inventory](assets/VRLT-010/full-pull-attempt2.json) found
zero resources with that fixture's tag and no objects under its S3 prefix.
The failed first-boot observation above stands.

## Additional installer round, attempt 1 of 2

**FAIL.** On 2026-12-26 the Small installer's `Custom::NcaCluster` resource returned
`terminating baseline machines - KeyError` on deletion. CloudFormation marked the
child `DELETE_FAILED` at 22:30:47 UTC and the parent at 22:30:56. The event names the
phase and exception class but omits the missing key. The runner's `cloudformation:us`
match was part of an AWS resource identifier. The events showed no permission denial
during teardown.

### Pinned helper and first boot

Before dispatch, one local pull reproduced the previous failure with the identical
bundle and registry. The original bundle SHA-256 was
`a1df89a391d938eed5b2dc97575ade55c883b26c06d8e2b4b1935577849d07d5`.
Ubuntu 24.04's `docker.io` package `29.1.3-0ubuntu3~24.04.2` sent an HTTPS HEAD
request to the loopback manifest and then the blob. Both stopped with
`tls: first record does not look like a TLS handshake`. The old HTTP server tried
to parse the binary handshake as an HTTP request.

The corrected loopback listener consumes the handshake record and returns a complete
HTTP 400 response. Docker can then use its normal local HTTP fallback. In a separate
fresh daemon the same pull downloaded five layers and `docker image inspect` returned
the exact reference below. Each daemon used its own WSL network, process and mount
namespaces, socket and data directory. No shared Docker configuration changed.

```sh
ref=127.0.0.1:39101/nca-aws@sha256:1f45eaf991a4fb16374af569f967d48d94fc229cfbaa2506b17d41ceffe7c0e5
docker pull "$ref"
docker image inspect --format '{{json .RepoDigests}}' "$ref"
```

Only `registry.py` changed in the private bundle, now SHA-256
`cd0220e2dc327e18e2b6716623751d085546e90a658e847fe1ac9d2930ef73fd`.
The verified NCA 1.2.9 binary retained SHA-256
`a07c1efb34818ae0371bb5edfaae6f91fb4625b65605c4ddf22680824afdca65`.
The source tree hashes and helper image were unchanged. On AWS the first
`t3.medium` prepared an offline Ubuntu 24.04 disk and waited for its encrypted snapshot
to complete. Both builder disks were gone by 22:17:48 UTC. The separate `t3.medium`
first boot confirmed the private image's clean state, binary, prerequisites and
exact helper pull and digest inspection. Preparation took 836 seconds.

### Small and cleanup

- All 16 child resources reached `CREATE_COMPLETE`. Repeating the same template with
  identical parameters returned no changes. The cluster ID, endpoint, physical IDs,
  network, disk and host inventory stayed identical. AWS showed one `m7i.large` with
  a 32 GiB encrypted root. The SDK saw one active voter serving ingress in us-east-1a
  and no separate workers.
- All 13 checks on the `t3.small` SDK client passed. Its own EC2 role session was
  verified and `DescribeStacks` denied before and after deployment. The SDK read the
  exported endpoint and cluster ID. The same pinned BusyBox app as the manual check
  had one ready pod on the combined host, no pending pods and the expected digest.
  Verified TLS 1.3 returned HTTP 200 and the expected body on the first request.
  The client, profile, role, disk, interface and client objects were removed.
- The runner stopped at the Small deletion failure and exited 1 after 1,764 seconds.
  It removed the temporary image, snapshot, bundle and expiry stack. The verified
  runner then confirmed the failed parent's tags, child identity and failure event,
  a terminated baseline host and zero remaining disks and interfaces. One ordinary
  cleanup-only `DeleteStack` on that parent succeeded by 22:33:55 UTC. No resource was
  retained or force-deleted. At 22:34:18 all four stacks and 31 resource entries
  reported `DELETE_COMPLETE`. Independent inventory found no owned active machines,
  disks, interfaces, networks, addresses, images, snapshots or S3 objects.
- The runner verified matching local settings and checked the intended STS caller,
  account, us-east-1 and $100 cap. The $14.00 full reservation fit. Only $0.15,
  $0.50 and $2.17 were booked, bringing the ledger to $87.26.

One attempt remains in this round. At the closing balance the $14.00 full reservation
would exceed the monthly cap by $1.26. The budget gate still applies.
Verify normal Small teardown after correcting the
installer failure, then cover the unobserved Resilient and existing-network installs,
repeats, SDK operations, customer scale change and deletions. The live manual and
negative-control phases were not repeated.

[Screened pull, runner, SDK, stack events and final inventory](assets/VRLT-010/full-pull-attempt1.json)

The single live invocation used the matching private bundle in
`NCA_INSTALLER_IMAGE_BUNDLE` and the verified AWS settings only in the local runner.

```sh
sha=a5fc167d661ebc092553147d7678bd881ff4fbe9
scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha" --full-installer
```

## Additional installer round, attempt 2 of 2

**PARTIAL_PASS.** On 2026-12-26 the corrected Small installation completed its
normal deletion. Resilient installed and repeated. The SDK read its endpoint
and cluster ID, then the fixture stopped on the spelling of the DNS name.
No attempt remains in this round.

### Build and budget

The clean WSL Ubuntu checkout at `f281ff32d7a19979dbc2e7b10f00411bb1f86ee7`
used the corrected lifecycle code and generated templates. The binary and helper
build inputs matched `a5fc167d6`. The repacked bundle passed the source, digest,
contents and platform checks. Its SHA-256 was
`1a89128d5ce0dea0a94ea8546f339f4ffb7ba6caf588e9d4b1d7ce2b98591d59`.
Two `t3.medium` machines prepared and booted a private Ubuntu 24.04 image.
The first boot verified NCA 1.2.9 with SHA-256
`a07c1efb34818ae0371bb5edfaae6f91fb4625b65605c4ddf22680824afdca65`,
clean state and the pinned helper pull. Preparation took 803 seconds.

The local AWS settings matched. STS and the test stack confirmed the intended
caller, account, us-east-1 and $100 limit. The earlier reservations remained in
the ledger. For each of the two load balancers over two hours per three-zone
layout, the [TCP rate](https://aws.amazon.com/elasticloadbalancing/pricing/)
and [IPv4 rate](https://aws.amazon.com/vpc/pricing/) gave
`$0.0225 + 35 × $0.006 + 3 × $0.005 = $0.2475`, rounded up to $0.25 per hour.
That allows 35 GB per hour on each balancer for a check budgeting 10 GB across
the layout. All other estimates and independent expiry timers stayed in place.
The full $12.00 estimate fit at $87.2646. The runner booked $0.15 for expiry,
$0.50 for the image, $2.17 for Small and $4.59 for Resilient. The ledger reached
$94.6746. It never booked the customer layout.

### Small and Resilient

- Both exact installer children reached `CREATE_COMPLETE`. Repeating each with
  the same template and inputs returned no updates. The cluster ID, endpoint,
  physical resources, network, host and disk identities and registrations
  stayed the same. Each host was an `m7i.large` with a 32 GiB encrypted root.
- Small had one active combined controller and ingress machine in us-east-1a.
  All 13 SDK checks passed on the separate `t3.small` client. The SDK read
  the same endpoint and ID. The pinned BusyBox app reached one ready pod, zero
  pending, and returned HTTP 200 with the expected body over TLS 1.3. The client
  role lacked CloudFormation access before and after deployment.
- Resilient had three private controller slots and three private worker slots,
  one of each in each of three zones. All three API targets on 7400 and three
  worker targets on each of 80 and 443 were healthy. The private `t3.small`
  client's EC2 sessions matched its role and instance. AWS denied both
  `DescribeStacks` calls.

### Why the SDK check stopped

At 23:18:12 UTC [the check](../../helpers/VRLT-010/client/check.py#L52)
reported `SDK endpoint and ID` false. It compared the exported endpoint literally
with `Cluster.endpoint`. The [SDK](../../../../../../sdk/python/src/nabedra_container_apps/_transport.py#L222)
lowercases the host. A read of the same child stack during teardown confirmed
that the exported cluster ID hash matched the SDK's exactly. The mixed-case
endpoint hash differed, and lowercasing the exported DNS name gave the exact SDK
endpoint hash. The scheme was already `https` and the port was 7400. The
[screened results](assets/VRLT-010/full-pull-attempt2.json) preserve both
hashes, the failed assertion and the deletion inventory.

### Automatic cleanup

The runner exited 1 after 2,651 seconds for the failed SDK assertion. Both
client stacks removed their instances, roles and profiles. Small and Resilient
deleted through their original parents without a second deletion request. The
runner verified removal of owned load balancers, target groups, networks,
disks and interfaces. It removed the private image, snapshot and bundle and
confirmed deletion of the expiry parent at 23:25:20 UTC.

At 23:25:32 UTC an independent inventory found all seven stacks and 98 entries
at `DELETE_COMPLETE`, all 11 EC2 instances terminated, and no remaining disks,
interfaces, images, snapshots, addresses, VPCs, subnets, security groups, NAT
gateways or run objects.

### Remaining observations

The SDK stopped before reading Resilient membership, voter and worker counts
or the scale policy with `WorkerMax=3`. Its deployment and HTTPS checks did
not run. The existing-network installer, repeat, deployment, scaling, target
group and network preservation and deletion remain unobserved. The earlier
[manual customer deployment](#manual-deployment-and-scaling-follow-up) and
[missing-input rejection](#incomplete-input-rejection) still apply. A future
authorized check should compare DNS names case-insensitively while retaining
the exact scheme, port and cluster ID checks.

The single invocation used the private bundle in `NCA_INSTALLER_IMAGE_BUNDLE`
and verified AWS settings in the runner process.

```sh
sha=f281ff32d7a19979dbc2e7b10f00411bb1f86ee7
scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha" --full-installer
```

## Resilient installer follow-up

**PASS.** One authorized attempt on 2026-12-26–27 UTC. The clean WSL Ubuntu
checkout at `64dc5400f4a8c34c57bec1f1ee6e78a7329d9302` used the same product,
private bundle and byte-identical Resilient template as the preceding attempt.
The SDK comparison now ignores only DNS letter case. Both URLs must match
`https://<host>:7400` exactly otherwise, and the cluster ID must match exactly.
The runner exited 0 after 3,255 seconds.

[Screened runner, SDK results, build hashes and final AWS inventory](assets/VRLT-010/resilient.json)

### Both installations

- Two `t3.medium` machines prepared and independently booted a private Ubuntu
  24.04 image in 812 seconds. The first boot verified a clean disk, prerequisites,
  the digest-pinned helper and NCA 1.2.9 with SHA-256
  `a07c1efb34818ae0371bb5edfaae6f91fb4625b65605c4ddf22680824afdca65`.
- The new network installation reached `CREATE_COMPLETE` with 59 resources.
  The customer installation reached it with 23. Both identical repeats returned
  no changes. The cluster IDs, endpoints, physical resources, hosts, volumes,
  interfaces and target registrations matched across each repeat.
- Each cluster ran six private `c6a.large` hosts with encrypted 32 GiB gp3 roots.
  The SDK matched the exported endpoint, cluster ID and all six EC2 identities.
  Before deployment it saw three voting controllers with quorum and three active
  ingress workers, one of each role in us-east-1a, 1b and 1c. The zone policy
  matched those zones. Minimum, maximum and actual workers were all three,
  with none joining. The three controllers did not consume worker slots.
- Each private `t3.small` SDK client's own EC2 role session matched its instance,
  and CloudFormation denied `DescribeStacks` before and after the SDK operations.
  The same pinned BusyBox app as Small and manual deployment matched the stored
  image, port, HTTPS route and requested scale. All ready pod digests matched.
  Each HTTPS probe returned HTTP 200 and the expected body over verified TLS 1.3
  on its first request.

| Network | Healthy targets per port | SDK checks | Ready pods and placement |
| --- | --- | --- | --- |
| New | 3 each on 7400, 443 and 80 | 19/19 | 1 on wC, 0 pending |
| Customer | 3 each on 7400 and 443 | 26/26 | 1 on wB, then 3 across wA, wB and wC, 0 pending |

The customer fixture supplied an existing VPC, three private subnets, a worker
security group and an empty HTTPS target group behind an internal network load
balancer. The installed hosts and registrations matched those selections.
After installer deletion the original network inventory, routes, security
rules, listener, target group attributes and empty registration list matched
their pre-installation values. Only then did the fixture remove that network.

### Budget and cleanup

The local settings matched. STS and the test stack confirmed the intended
caller, account, us-east-1 and $100 cap. The previous resources were gone.
AWS offered both instance types in the three zones used. The
[regional price list](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-1/index.csv)
priced Linux On-Demand `c6a.large` at $0.0765 per hour and gp3 at $0.08 per
GB-month. The runner reserved two hours for the six private hosts, disks,
three gateways, two load balancers and addresses including rollback.

The prepared disk included dependencies and the local helper registry.
The check used one small pinned app, a compressed SDK and single HTTPS probes.
It budgeted 2 GB at $0.16/GB per layout and five
[TCP capacity units](https://aws.amazon.com/elasticloadbalancing/pricing/)
per load balancer per hour. This covers 5 GB/h or 4,000 new connections/s
on each. The prior pre-deployment run's three gateways received 2,055,746
bytes in total and both load balancers reported zero consumed units in 12
samples each. These observations exclude deployment and scaling.

Each layout reserved $2.24 including the original client and service allowances.
The independent expiry guard and image reserved $0.15 and $0.50. The resulting
$5.13 booking brought the monthly ledger from $94.6746 to $99.8046, retaining
all earlier reservations. The ledger tracks reservations separately from the AWS invoice.

Both clients and installers deleted normally. The runner verified removal of
all owned load balancers and target groups, removed the image, snapshot and
bundle and released the expiry guard last. At 00:22:49 UTC on December 27 the
independent inventory found all eight stacks and 141 resource entries at
`DELETE_COMPLETE`, all 16 machines terminated and no remaining disks,
interfaces, addresses, VPCs, subnets, security groups, gateways, images,
snapshots or run objects.

The invocation used the matching private bundle in `NCA_INSTALLER_IMAGE_BUNDLE`
and verified local credentials only in the runner process.

```sh
sha=64dc5400f4a8c34c57bec1f1ee6e78a7329d9302
scripts/aws/check run VRLT-010 --ref "$sha" --network "$sha" --full-installer --resilient-only
```
