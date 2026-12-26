# VRLT-010 · Installer is optional and repeatable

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
